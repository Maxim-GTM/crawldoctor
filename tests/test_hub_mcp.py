"""Claude's MCP server (app/hub_mcp), called the way GTM Hub calls it: a signed pass for one member, then
JSON-RPC to /api/mcp.

No server or Postgres needed for most of it (in-memory SQLite):
    pytest tests/test_hub_mcp.py
The checks that need Postgres (read-only transactions, statement timeouts, a person's timeline) run when
CRAWLDOCTOR_TEST_PG_URL points at an empty database migrated with `alembic upgrade head`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base
from app.hub_mcp import ask, exports, gtm_mcp, runtime
from app.hub_mcp.privacy import mask_email, mask_name, mask_row
from app.hub_mcp.server import INSTRUCTIONS, hub
from app.models.enrichment import IpEnrichment
from app.models.funnel import FunnelConfig
from app.models.summary import JourneySummary, LeadSummary
from app.models.user import User
from app.models.visit import Visit, VisitEvent, VisitSession
from app.services import hub as hub_sso

NOW = datetime.now(timezone.utc).replace(microsecond=0)
KEY = Ed25519PrivateKey.generate()
APP = settings.hub_app_slug

PG_URL = os.getenv("CRAWLDOCTOR_TEST_PG_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="set CRAWLDOCTOR_TEST_PG_URL to a migrated Postgres database")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_pass(**overrides: Any) -> str:
    now = int(time.time())
    claims = {"sub": "hub-jane", "email": "jane@example.com", "name": "Jane Doe", "role": "user", "use": "gtm-dashboard-pass",
              "aud": f"gtm:{APP}", "iat": now, "exp": now + 60}
    claims.update(overrides)
    head = b64(json.dumps({"alg": "EdDSA", "kid": "k1", "typ": "JWT"}).encode())
    body = b64(json.dumps(claims).encode())
    return f"Bearer {head}.{body}.{b64(KEY.sign(f'{head}.{body}'.encode()))}"


ADMIN = {"sub": "hub-ada", "email": "ada@example.com", "name": "Ada Admin", "role": "admin"}


def _ts(**delta: Any) -> datetime:
    return NOW - timedelta(**delta)


def seed(db: Any) -> None:
    for sid, cid, country, ref, last in [
        ("s-alice", "cid-alice", "US", "www.google.com", _ts(hours=1)),
        ("s-bot", "cid-googlebot", "US", None, _ts(hours=2)),
        ("s-bob", "cid-bob", "IN", "chatgpt.com", _ts(days=2)),
    ]:
        db.add(VisitSession(id=sid, client_id=cid, ip_address="10.0.0.1", user_agent="Mozilla/5.0", country=country, entry_referrer_domain=ref,
                            first_visit=last - timedelta(minutes=10), last_visit=last, visit_count=2))
    for vid, sid, cid, crawler, bot, path, source, when in [
        (1, "s-alice", "cid-alice", None, False, "/pricing", "www.google.com", _ts(hours=1)),
        (2, "s-alice", "cid-alice", None, False, "/book-a-demo", "www.getmaxim.ai", _ts(minutes=50)),
        (3, "s-bot", "cid-googlebot", "GoogleBot", True, "/pricing", None, _ts(hours=2)),
        (4, "s-bob", "cid-bob", None, False, "/articles/gateways", "chatgpt.com", _ts(days=2)),
        (5, "s-bob", "cid-bob", None, False, "/pricing", "chatgpt.com", _ts(days=2, minutes=-5)),
        (6, "s-bob", "cid-bob", None, False, "/pricing", "chatgpt.com", _ts(days=20)),
    ]:
        db.add(Visit(id=vid, session_id=sid, client_id=cid, crawler_type=crawler, is_bot=bot, page_domain="www.getmaxim.ai",
                     path=path, page_url=f"https://www.getmaxim.ai{path}", source=source, country="US", ip_address="10.0.0.1",
                     user_agent="Mozilla/5.0", timestamp=when, tracking_id="maxim-site"))
    db.add(VisitEvent(id=101, session_id="s-alice", visit_id=2, client_id="cid-alice", event_type="form_submit",
                      page_url="https://www.getmaxim.ai/book-a-demo", path="/book-a-demo", timestamp=_ts(minutes=45),
                      event_data={"form_values": {"email": "alice@acme.dev", "Company": "Acme Robotics"}}))
    db.add(VisitEvent(id=102, session_id="s-alice", visit_id=2, client_id="cid-alice", event_type="click",
                      page_url="https://www.getmaxim.ai/book-a-demo", path="/book-a-demo", timestamp=_ts(minutes=49),
                      event_data={"element_text": "Book a demo", "value": "secret typed text"}))
    db.add(LeadSummary(client_id="cid-alice", email="alice@acme.dev", name="Alice Example", captured_path="/book-a-demo",
                       captured_at=_ts(minutes=45), last_seen=_ts(minutes=45), source="www.google.com",
                       captured_data=json.dumps({"Email": "alice@acme.dev", "Company": "Acme Robotics"})))
    db.add(LeadSummary(client_id="cid-bob", email="bob@globex.io", name="Bob Stone", captured_path="/enterprise",
                       captured_at=_ts(days=2), last_seen=_ts(days=2), source="chatgpt.com",
                       captured_data=json.dumps({"email": "bob@globex.io"})))
    db.add(JourneySummary(client_id="cid-alice", email="alice@acme.dev", name="Alice Example", has_captured_data=1,
                          form_fill_count=1, visit_count=2, first_seen=_ts(hours=1), last_seen=_ts(minutes=45),
                          source="www.google.com", path_sequence="/pricing → /book-a-demo"))
    db.add(IpEnrichment(ip="10.0.0.1", company_domain="acme.dev", company_name="Acme", company_type="business", status="success"))
    # Jane has used CrawlDoctor before; Ada (an admin) never has.
    db.add(User(id=7, username="jane@example.com", email="jane@example.com", hashed_password="x", hub_user_id="hub-jane", is_active=True))
    db.commit()


@pytest.fixture(scope="module")
def sqlite() -> Any:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[t.__table__ for t in (VisitSession, Visit, VisitEvent, LeadSummary, JourneySummary, IpEnrichment, User, FunnelConfig)])
    with engine.begin() as conn:  # JSONB has no SQLite form
        conn.execute(text("CREATE TABLE journey_form_fills (id INTEGER PRIMARY KEY, client_id TEXT, visit_event_id INTEGER, timestamp DATETIME, "
                          "page_url TEXT, path TEXT, form_values JSON, filled_fields INTEGER, form_id TEXT, form_action TEXT, form_type TEXT)"))
    db = sessionmaker(bind=engine)()
    seed(db)
    db.close()
    return engine


@pytest.fixture(scope="module")
def client(sqlite: Any) -> Any:
    """One app for the module: the MCP server's session manager runs once per process."""
    app = FastAPI()

    @app.get("/{anything:path}")
    def spa(anything: str) -> dict[str, str]:  # the dashboard's catch-all must not hide /api/mcp
        return {"page": anything}

    gtm_mcp.add_to_starlette(app, hub)
    app.router.routes.insert(1, exports.router.routes[0])
    with TestClient(app, headers={"host": "localhost:8000"}) as c:
        yield c


@pytest.fixture(autouse=True)
def wiring(monkeypatch: pytest.MonkeyPatch, sqlite: Any) -> None:
    gtm_mcp.forget_hub_keys()
    monkeypatch.setattr(gtm_mcp, "_fetch_keys", lambda url: {"k1": KEY.public_key()})
    runtime.use_engine(sqlite)


HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json", "mcp-protocol-version": "2025-11-25"}


def rpc(client: Any, method: str, params: dict[str, Any] | None = None, authorization: str | None = None) -> tuple[int, Any]:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    auth = make_pass() if authorization is None else authorization
    res = client.post("/api/mcp", content=body, headers={**HEADERS, **({"authorization": auth} if auth else {})})
    return res.status_code, res.json()


def call(client: Any, tool_name: str, args: dict[str, Any] | None = None, **who: Any) -> tuple[str, Any, bool]:
    """(message, data, isError) of one tool call."""
    status, body = rpc(client, "tools/call", {"name": tool_name, "arguments": args or {}}, make_pass(**who))
    assert status == 200, body
    result = body["result"]
    text_ = result["content"][0]["text"]
    message, _, rest = text_.partition("\n")
    return message, (json.loads(rest) if rest else None), bool(result.get("isError"))


# ── Through the kit ───────────────────────────────────────────────────────────

TOOLS = {"ask_first", "overview", "top_pages", "channels", "ai_referrals", "companies", "tracking_health", "list_activity",
         "get_visitor", "list_journeys", "list_leads", "funnels", "edit_funnel", "export", "maintenance"}


def test_tools_are_listed_with_their_levels(client: Any) -> None:
    status, body = rpc(client, "tools/list")
    assert status == 200, body
    tools = {t["name"]: t for t in body["result"]["tools"]}
    assert set(tools) == TOOLS
    assert tools["edit_funnel"]["_meta"] == {"gtm/level": {"level": "change"}}
    held = tools["maintenance"]["_meta"]["gtm/level"]
    assert held["level"] == "delete" and held["preview"] == {"args": {"dryRun": True}}
    assert held["when"][0] == {"arg": "dryRun", "level": "read", "is": True}
    assert held["when"][1] == {"arg": "action", "level": "outside", "is": "enrich_ips"}
    for name in TOOLS - {"edit_funnel", "maintenance"}:
        assert tools[name]["_meta"] == {"gtm/level": {"level": "read"}}, name
    for t in tools.values():
        assert t["description"] and t["title"], t["name"]
        assert "outputSchema" not in t, t["name"]


def test_the_tool_list_stays_small(client: Any) -> None:
    """Claude Code reads the whole list through the hub; instructions past ~4,000 characters are cut."""
    _, body = rpc(client, "tools/list")
    size = len(json.dumps(body["result"]["tools"], separators=(",", ":")))
    assert size < 25_000, f"tools/list is {size} bytes"
    assert len(INSTRUCTIONS) < 3_800
    _, init = rpc(client, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    assert init["result"]["instructions"] == INSTRUCTIONS


MONITOR = {"sub": "hub-monitor", "email": "monitor@hub.agitracker.io", "name": "GTM Hub monitor", "role": "user"}


def test_the_hubs_monitor_lists_tools_without_touching_the_database(client: Any, sqlite: Any) -> None:
    """Every 5 minutes the hub lists each dashboard's tools as a system identity nobody signed in as: starting a
    call and listing must work without that member in our tables, and must write (or even read) nothing."""
    from sqlalchemy import event

    from app.database import engine as dashboard_engine

    used: list[str] = []
    listeners = [(e, lambda *a, n=name: used.append(n)) for e, name in ((sqlite, "mcp"), (dashboard_engine, "dashboard"))]
    for e, fn in listeners:
        event.listen(e, "checkout", fn)
    try:
        status, body = rpc(client, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "gtm-hub", "version": "1"}}, make_pass(**MONITOR))
        assert status == 200 and body["result"]["serverInfo"]["name"] == "crawldoctor"
        status, body = rpc(client, "tools/list", authorization=make_pass(**MONITOR))
        assert status == 200 and {t["name"] for t in body["result"]["tools"]} == TOOLS
    finally:
        for e, fn in listeners:
            event.remove(e, "checkout", fn)
    assert used == [], "listing tools must not use the database"
    db = sessionmaker(bind=sqlite)()
    assert db.query(User).filter(User.hub_user_id == "hub-monitor").count() == 0
    db.close()


def test_only_the_exact_mcp_path_skips_the_dashboards_sign_in() -> None:
    """The pass is the sign-in at /api/mcp alone (POST, GET, DELETE). Nothing next to it gets in without one."""
    from app.main import app as real_app

    # The kit's route: exactly /api/mcp, for the methods MCP uses (Starlette adds HEAD to GET).
    kit = [r for r in real_app.router.routes if type(r).__name__ == "Route" and str(getattr(r, "path", "")).startswith("/api/mcp")]
    assert [(r.path, sorted(r.methods)) for r in kit] == [("/api/mcp", ["DELETE", "GET", "HEAD", "POST"])]
    plain = TestClient(real_app, raise_server_exceptions=False)  # no lifespan: nothing below may get far enough to need it
    assert plain.post("/api/mcp", content="{}", headers=HEADERS).status_code == 401
    assert plain.post("/api/mcp/", content="{}", headers=HEADERS).status_code == 401  # redirected to /api/mcp, which checks
    assert plain.put("/api/mcp", content="{}", headers={**HEADERS, "authorization": make_pass()}).status_code == 405
    for path in ("/api/mcpx", "/api/mcp/tools", "/api/mcp/export", "/api/mcp/x/y"):
        assert plain.post(path, content="{}", headers={**HEADERS, "authorization": make_pass()}).status_code in (404, 405), path
        assert plain.get(path, headers={"authorization": make_pass()}).status_code in (404, 405), path
    # Export links carry their own check (a signed link, and the hub asked again), never a pass.
    assert plain.get("/api/mcp/export/not-a-link", headers={"authorization": make_pass()}).status_code == 410
    # A hub pass is no sign-in for the dashboard's own API, however the path is spelled.
    for path in ("/api/v1/analytics/summary", "/api/mcp/../v1/analytics/summary", "/api/mcp/%2E%2E/v1/analytics/summary"):
        status = plain.get(path, headers={"authorization": make_pass()}).status_code
        assert status in (401, 404), (path, status)


@pytest.mark.parametrize("authorization", ["", "Bearer cd_personal_api_key", None])
def test_without_a_hub_pass_nothing_answers(client: Any, authorization: str | None) -> None:
    auth = make_pass(aud="gtm:another-dashboard") if authorization is None else authorization
    status, body = rpc(client, "tools/list", authorization=auth)
    assert status == 401 and body["error"]["code"] == -32001


def test_the_dashboards_own_routes_still_answer(client: Any) -> None:
    assert client.get("/somewhere").json() == {"page": "somewhere"}


# ── Asking first ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tool,args", [
    ("overview", {}), ("top_pages", {}), ("channels", {}), ("ai_referrals", {}), ("companies", {}),
    ("list_activity", {"view": "sessions"}), ("list_journeys", {}), ("list_leads", {}), ("funnels", {}), ("export", {"kind": "leads"}),
])
def test_a_report_without_a_period_asks_instead_of_guessing(client: Any, tool: str, args: dict[str, Any]) -> None:
    message, data, error = call(client, tool, args)
    assert not error and message == "A choice for the user first."
    (question,) = data["ask"]
    assert question["header"] == "Period" and len(question["header"]) <= 12
    assert [o["set"].get("days") for o in question["options"][:2]] == [7, 30]
    assert 2 <= len(question["options"]) <= 4 and "Nothing was read" in data["note"]


def test_ask_first_gives_real_options(client: Any) -> None:
    _, data, _ = call(client, "ask_first", {"topic": "edit_funnel"})
    funnel_q, steps_q = data["ask"]
    labels = [o["label"] for o in funnel_q["options"]]
    assert labels[-1] == "A new funnel" and len(labels) == 4  # three of the default funnels, then new
    assert funnel_q["others"]  # the fourth default funnel
    assert steps_q["options"][0]["label"] in ("/book-a-demo", "/enterprise")  # where leads filled in forms
    _, data, _ = call(client, "ask_first", {"topic": "funnel"})
    assert [q["header"] for q in data["ask"]] == ["Funnel", "Period"]


@pytest.mark.parametrize("args,why", [
    ({"days": 7, "start": "2026-01-01"}, "either days"),
    ({"start": "yesterday"}, "YYYY-MM-DD"),
    ({"end": "2026-01-01"}, "start too"),
    ({"start": "2024-01-01", "end": "2026-01-01"}, "At most"),
])
def test_bad_periods_are_refused(client: Any, args: dict[str, Any], why: str) -> None:
    message, _, error = call(client, "overview", args)
    assert error and why in message


# ── Reports ───────────────────────────────────────────────────────────────────


def test_overview_matches_the_screens_numbers(client: Any, sqlite: Any) -> None:
    from app.api.analytics import analytics_service

    _, data, error = call(client, "overview", {"days": 7, "daily": True})
    assert not error
    db = sessionmaker(bind=sqlite)()
    start = datetime.combine((NOW - timedelta(days=7)).date(), datetime.min.time(), timezone.utc)
    end = datetime.combine(NOW.date(), datetime.max.time(), timezone.utc).replace(microsecond=0)
    screen = analytics_service.get_visitor_summary(db, start_date=start, end_date=end)
    db.close()
    assert data["now"]["total_visits"] == screen["total_visits"] == 5
    assert data["now"]["unique_visitors"] == screen["unique_visitors"]
    assert data["period"] == {"start": start.date().isoformat(), "end": NOW.date().isoformat()}
    assert data["before"]["total_visits"] == 0 and "daily" in data


def test_traffic_reports(client: Any) -> None:
    _, pages, _ = call(client, "top_pages", {"days": 30})
    assert pages["pages"][0]["path"] == "/pricing"
    _, data, _ = call(client, "channels", {"days": 30})
    assert {c["channel"] for c in data["channels"]} >= {"Search", "AI assistants"}
    _, data, _ = call(client, "ai_referrals", {"days": 30})
    assert data["assistants"][0]["assistant"] == "ChatGPT" and "daily" not in data
    assert data["leads"] and all("***@" in (lead.get("email") or "***@") for lead in data["leads"])
    _, data, _ = call(client, "companies", {"days": 30})
    assert data["companies"][0]["domain"] == "acme.dev"
    _, data, error = call(client, "tracking_health")
    assert not error and data["sites"][0]["domain"] == "www.getmaxim.ai"


def test_lists_mask_people_and_leave_out_what_they_typed(client: Any) -> None:
    _, data, _ = call(client, "list_leads", {"days": 30})
    alice = next(lead for lead in data["leads"] if lead["client_id"] == "cid-alice")
    assert alice["email"] == "a***@acme.dev" and alice["name"] == "A. E."
    assert alice["company"] == "Acme Robotics" and "captured_data" not in alice
    assert data["total"] == 2 and data["more"] is False
    assert "alice@acme.dev" not in json.dumps(data) and "Alice Example" not in json.dumps(data)

    _, data, _ = call(client, "list_journeys", {"days": 30})
    assert data["journeys"][0]["email"] == "a***@acme.dev"
    _, data, _ = call(client, "list_activity", {"view": "people", "days": 30, "converted": True})
    assert "alice@acme.dev" not in json.dumps(data)
    _, data, _ = call(client, "list_activity", {"view": "sessions", "days": 30, "visitor": "human"})
    assert data["sessions"] and all("ip_address" not in s for s in data["sessions"])
    _, data, _ = call(client, "list_activity", {"view": "events", "limit": 10})
    events = {e["id"]: e for e in data["events"]}
    assert events[101]["form_fields"] == ["Company", "email"] and "event_data" not in events[101]
    assert events[102]["event"] == {"element_text": "Book a demo"}  # what was clicked, nothing typed
    assert "Acme Robotics" not in json.dumps(data) and "secret typed text" not in json.dumps(data)


def test_lists_are_paged(client: Any) -> None:
    _, data, _ = call(client, "list_leads", {"days": 30, "limit": 1})
    assert data["shown"] == 1 and data["total"] == 2 and data["more"] is True
    _, data, _ = call(client, "list_leads", {"days": 30, "limit": 1, "offset": 1})
    assert data["more"] is False
    status, body = rpc(client, "tools/call", {"name": "list_leads", "arguments": {"days": 30, "limit": 500}})
    assert body["result"]["isError"]  # at most 100 a page


def test_masking() -> None:
    assert mask_email("alice@acme.dev") == "a***@acme.dev" and mask_email(None) is None
    assert mask_name("Alice B. Example") == "A. B. E." and mask_name("bob@x.io") == "b***@x.io"
    row = mask_row({"email": "e@x.io", "name": "Eve", "captured_data": "{}", "form_values": {"a": 1}, "url_params": {"q": 1},
                    "captured_page": "https://www.getmaxim.ai/demo?email=e%40x.io&utm_source=g#top"})
    assert row == {"email": "e***@x.io", "name": "E.", "captured_page": "https://www.getmaxim.ai/demo"}


# ── Funnels ───────────────────────────────────────────────────────────────────


def test_funnel_questions(client: Any) -> None:
    message, data, _ = call(client, "funnels", {"days": 30, "step": 0, "people": "reached"})
    assert message == "A choice for the user first." and data["ask"][0]["header"] == "Funnel"
    assert [o["set"]["funnel"] for o in data["ask"][0]["options"]][:2] == ["demo_to_schedule", "signup"]
    message, _, error = call(client, "funnels", {"days": 30, "funnel": "nope"})
    assert error and "demo_to_schedule" in message
    message, _, error = call(client, "funnels", {"days": 30, "funnel": "signup", "people": "dropped"})
    assert error and "which step" in message


def test_editing_a_funnel_asks_first_then_saves_for_that_member_only(client: Any, sqlite: Any) -> None:
    steps = [{"label": "Visited /pricing", "type": "page", "path": "/pricing"},
             {"label": "Booked", "type": "event", "path": "/book-a-demo"}]
    message, data, _ = call(client, "edit_funnel", {"action": "add", "label": "MCP test funnel", "steps": steps})
    assert message == "A choice for the user first." and "Nothing was saved" in data["note"]
    db = sessionmaker(bind=sqlite)()
    assert db.query(FunnelConfig).count() == 0
    db.close()

    message, data, error = call(client, "edit_funnel", {"action": "add", "label": "MCP test funnel", "steps": steps, "decidedBy": "user"})
    assert not error and data["saved"]["key"] == "mcp_test_funnel"
    assert data["saved"]["steps"][1]["event_type"] == "form_submit"
    assert data["funnels"][-1] == "mcp_test_funnel" and len(data["funnels"]) == 5

    _, data, _ = call(client, "ask_first", {"topic": "funnel"})
    assert "mcp_test_funnel" in json.dumps(data)
    # Another member still has the defaults.
    _, data, _ = call(client, "ask_first", {"topic": "funnel"}, **ADMIN)
    assert "mcp_test_funnel" not in json.dumps(data)

    _, _, error = call(client, "edit_funnel", {"action": "add", "label": "MCP test funnel", "steps": steps, "decidedBy": "user"})
    assert error
    message, _, error = call(client, "edit_funnel", {"action": "change", "funnel": "mcp_test_funnel", "steps": [{"label": "x", "type": "page", "path": "pricing"}], "decidedBy": "user"})
    assert error and "starts with /" in message
    _, data, error = call(client, "edit_funnel", {"action": "change", "funnel": "mcp_test_funnel", "label": "Renamed", "decidedBy": "claude"})
    assert not error and data["saved"]["label"] == "Renamed" and len(data["saved"]["steps"]) == 2
    _, data, error = call(client, "edit_funnel", {"action": "remove", "funnel": "mcp_test_funnel", "decidedBy": "user"})
    assert not error and data["removed"]["label"] == "Renamed" and "mcp_test_funnel" not in data["funnels"]

    db = sessionmaker(bind=sqlite)()
    (row,) = db.query(FunnelConfig).all()
    assert row.user_id == 7 and len(row.config["funnels"]) == 4  # Jane's account, back to the four
    db.close()


def test_a_first_change_makes_the_members_account(client: Any, sqlite: Any) -> None:
    steps = [{"label": "Pricing", "type": "page", "path": "/pricing"}]
    _, data, error = call(client, "edit_funnel", {"action": "add", "funnel": "ada_test", "label": "Ada's", "steps": steps, "decidedBy": "user"}, **ADMIN)
    assert not error, data
    db = sessionmaker(bind=sqlite)()
    ada = db.query(User).filter(User.email == "ada@example.com").one()
    assert ada.hub_user_id == "hub-ada" and ada.is_superuser
    db.close()
    call(client, "edit_funnel", {"action": "remove", "funnel": "ada_test", "decidedBy": "user"}, **ADMIN)


# ── People ────────────────────────────────────────────────────────────────────


def test_an_unknown_person_says_where_ids_are(client: Any) -> None:
    message, _, error = call(client, "get_visitor", {"id": "cid-nobody"})
    assert error and "list_leads" in message


def test_a_session_opens_without_its_ip(client: Any) -> None:
    _, data, error = call(client, "get_visitor", {"id": "s-alice"})
    assert not error and data["session"]["client_id"] == "cid-alice" and "ip_address" not in data["session"]
    assert data["total"] == len(data["timeline"]) > 0


# ── Maintenance ───────────────────────────────────────────────────────────────


def test_maintenance_is_for_admins(client: Any) -> None:
    message, _, error = call(client, "maintenance", {"action": "rebuild_summaries", "days": 30, "dryRun": True})
    assert error and "admins" in message


def test_rebuild_previews_then_queues(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.background.runner import job_runner

    queued: list[Any] = []

    async def enqueue(name: str, payload: dict[str, Any], dedup_key: str | None = None) -> bool:
        queued.append((name, payload))
        return True

    monkeypatch.setattr(job_runner, "enqueue", enqueue)
    message, _, error = call(client, "maintenance", {"action": "rebuild_summaries"}, **ADMIN)
    assert error and "how many days" in message
    message, data, _ = call(client, "maintenance", {"action": "rebuild_summaries", "days": 30, "dryRun": True}, **ADMIN)
    assert data == {"people": 1, "days": 30} and not queued  # Alice's form fill
    _, data, error = call(client, "maintenance", {"action": "rebuild_summaries", "days": 30}, **ADMIN)
    assert not error and queued == [("recompute_journey", {"client_id": "cid-alice"})]


# ── Export links ──────────────────────────────────────────────────────────────


def _link(client: Any, **args: Any) -> str:
    _, data, error = call(client, "export", args)
    assert not error, data
    return data["curl"].split('"')[-2]


def test_an_export_link_downloads_the_screens_csv(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def verify_member(member_id: str) -> None:
        asked.append(member_id)

    monkeypatch.setattr(hub_sso, "verify_member", verify_member)
    url = _link(client, kind="leads", days=30)
    assert url.startswith(settings.app_public_url.rstrip("/") + "/api/mcp/export/")
    path = "/api/mcp/export/" + url.rsplit("/api/mcp/export/", 1)[1]
    res = client.get(path)
    assert res.status_code == 200, res.text
    assert asked == ["hub-jane"]
    assert "alice@acme.dev" in res.text  # an export is the full file, as on the screen
    assert res.headers["content-disposition"].startswith("attachment; filename=crawldoctor_leads_")


def test_export_links_end(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(member_id: str) -> None:
        raise hub_sso.MemberForbidden("they no longer have access to CrawlDoctor in the GTM Hub")

    token, _ = exports.sign("leads", "hub-jane", {"start": "2026-01-01", "end": "2026-01-02"})
    assert exports.read(token)["k"] == "leads"
    assert exports.read(token, now=time.time() + settings.mcp_export_link_minutes * 60 + 1) is None
    body, sig = token.split(".")
    forged = b64(json.dumps({"k": "visits", "m": "hub-jane", "f": {}, "x": int(time.time()) + 600, "n": "0"}).encode())
    assert exports.read(f"{forged}.{sig}") is None and exports.read("nonsense") is None
    assert client.get(f"/api/mcp/export/{forged}.{sig}").status_code == 410
    monkeypatch.setattr(hub_sso, "verify_member", refuse)
    res = client.get(f"/api/mcp/export/{token}")
    assert res.status_code == 403 and "no longer have access" in res.json()["detail"]


# ── Kept apart from tracking ──────────────────────────────────────────────────


def test_calls_run_a_few_at_a_time_and_a_full_queue_says_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_max_concurrent_calls", 2)
    monkeypatch.setattr(settings, "mcp_queue_seconds", 0.3)
    running, peak, lock = [0], [0], threading.Lock()

    def slow() -> str:
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.2)
        with lock:
            running[0] -= 1
        return "done"

    async def main() -> list[Any]:
        ticks: list[float] = []

        async def heartbeat() -> None:  # the event loop tracking runs on
            for _ in range(10):
                t = time.perf_counter()
                await asyncio.sleep(0.01)
                ticks.append(time.perf_counter() - t)

        results = await asyncio.gather(*(runtime.in_slot(slow) for _ in range(4)), heartbeat(), return_exceptions=True)
        busy = await asyncio.gather(*(runtime.in_slot(lambda: time.sleep(0.5)) for _ in range(3)), return_exceptions=True)
        return [results, busy, max(ticks)]

    results, busy, worst_tick = asyncio.run(main())
    assert results[:4] == ["done"] * 4 and peak[0] == 2
    assert worst_tick < 0.1, "the event loop stayed free while reports ran"
    assert sum(isinstance(r, runtime.Busy) for r in busy) == 1


def test_a_full_queue_answers_busy_through_the_tool(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def full(fn: Any) -> Any:
        raise runtime.Busy()

    from app.hub_mcp import server

    monkeypatch.setattr(server, "in_slot", full)
    message, _, error = call(client, "overview", {"days": 7})
    assert error and "Try again in a minute" in message


# ── Postgres only ─────────────────────────────────────────────────────────────


@pytest.fixture
def pg(monkeypatch: pytest.MonkeyPatch) -> Any:
    engine = create_engine(PG_URL)  # type: ignore[arg-type]
    with engine.begin() as conn:
        for table in ("visit_events", "visits", "visit_sessions", "lead_summaries", "journey_summaries", "journey_form_fills", "funnel_configs", "users", "ip_enrichment"):
            conn.execute(text(f"DELETE FROM {table}"))
    db = sessionmaker(bind=engine)()
    seed(db)
    db.execute(text("INSERT INTO journey_form_fills (client_id, timestamp, path, page_url, form_values) VALUES "
                    "('cid-alice', now() - interval '45 minutes', '/book-a-demo', 'https://www.getmaxim.ai/book-a-demo', "
                    "'{\"email\": \"alice@acme.dev\", \"Company\": \"Acme Robotics\"}')"))
    db.commit()
    db.close()
    runtime.use_engine(engine)
    yield engine
    engine.dispose()


@needs_pg
def test_reads_cannot_write(pg: Any) -> None:
    with pytest.raises(Exception, match="read-only transaction"):
        with runtime.db_session() as db:
            db.execute(text("DELETE FROM lead_summaries"))
    with runtime.db_session() as db:
        assert db.execute(text("SHOW statement_timeout")).scalar() in (f"{settings.mcp_statement_timeout_ms}ms", f"{settings.mcp_statement_timeout_ms // 1000}s")
    with runtime.db_session(write=True) as db:
        db.execute(text("UPDATE lead_summaries SET name = name"))


@needs_pg
def test_a_slow_query_is_stopped_and_says_so(client: Any, pg: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.analytics import analytics_service

    monkeypatch.setattr(settings, "mcp_statement_timeout_ms", 200)

    def slow(db: Any, **kwargs: Any) -> Any:
        db.execute(text("SELECT pg_sleep(2)"))

    monkeypatch.setattr(analytics_service, "get_visitor_summary", slow)
    started = time.perf_counter()
    message, _, error = call(client, "overview", {"days": 7})
    assert error and "longer than" in message and time.perf_counter() - started < 1.5


@needs_pg
def test_a_person_in_full(client: Any, pg: Any) -> None:
    _, data, error = call(client, "get_visitor", {"id": "cid-alice"})
    assert not error, data
    assert data["lead"]["form_fills"][0]["form_values"]["email"] == "alice@acme.dev"  # in full on one record
    assert data["attribution"]["first_touch"]["source"] == "www.google.com"
    assert data["sessions"][0]["session_id"] == "s-alice" and data["total"] == len(data["timeline"]) == 4


@needs_pg
def test_funnels_count_like_the_screen(client: Any, pg: Any) -> None:
    from app.api.analytics import analytics_service

    _, data, error = call(client, "funnels", {"days": 30})
    assert not error, data
    db = sessionmaker(bind=pg)()
    p = ask.period(None, None, 30)
    screen = analytics_service.get_funnel_summary(db, start_date=p.start, end_date=p.end, config=None)
    db.close()
    assert data["funnels"] == screen["funnels"]

    steps = [{"label": "Visited /pricing", "type": "page", "path": "/pricing"}, {"label": "Booked", "type": "page", "path": "/book-a-demo"}]
    _, _, error = call(client, "edit_funnel", {"action": "add", "funnel": "mcp_test", "label": "MCP test", "steps": steps, "decidedBy": "user"})
    assert not error
    _, data, error = call(client, "funnels", {"days": 30, "funnel": "mcp_test"})
    assert not error, data
    assert [s["count"] for s in data["stages"]] == [3, 1]  # Alice, Bob and the crawler saw pricing (as on the screen); Alice went on
    assert data["steps"][0]["path"] == "/pricing" and "timing" in data
    _, data, _ = call(client, "funnels", {"days": 30, "funnel": "mcp_test", "step": 0, "people": "dropped"})
    assert sorted(r["client_id"] for r in data["rows"]) == ["cid-bob", "cid-googlebot"]
    assert "bob@globex.io" not in json.dumps(data)
    message, _, error = call(client, "funnels", {"days": 30, "funnel": "mcp_test", "step": 5, "people": "reached"})
    assert error and "step is 0 to 1" in message
    call(client, "edit_funnel", {"action": "remove", "funnel": "mcp_test", "decidedBy": "user"})
