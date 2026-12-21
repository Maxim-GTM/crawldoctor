"""GTM MCP kit, Python, v1.0.0. The source is kit/python/gtm_mcp.py in Maxim-GTM/gtm-hub: copy it as it is, and
change it there first (kit/README.md). Needs `mcp>=2.4,<3` and `cryptography`, plus Flask or Starlette (FastAPI) for
the way it is served.

What a dashboard's MCP server needs to be used through the hub (hub.agitracker.io/mcp), as in the TypeScript kit:
  verify_hub_pass  who a call is for. The hub signs a pass for one person, this dashboard and 60 seconds.
  level            how far a tool goes, so the hub can ask the person before it publishes, sends or deletes.
  cost             what a call cost, so the hub can keep people's monthly limit.
And how it is served: HubMcp holds the server; add_to_starlette (FastAPI, Starlette) or flask_blueprint (Flask under
gunicorn) puts it at /api/mcp. A tool reads who it runs for with current_member().
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import functools
import inspect
import json
import logging
import re
import threading
import time
import urllib.request
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable, Literal

import anyio.to_thread
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

VERSION = "1.0.0"
log = logging.getLogger("gtm_mcp")

PASS_USE = "gtm-dashboard-pass"
MAX_PASS_SECONDS = 60
# The hub and its dashboards share a clock on one host; this covers rounding.
SKEW_SECONDS = 5
KEYS_TTL_SECONDS = 600
# After an unknown key id, how soon the hub may be asked for its keys again.
REFETCH_SECONDS = 10

# ── Who a call is for ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class HubMember:
    id: str
    email: str
    name: str
    role: Literal["admin", "user"]


@dataclass(frozen=True)
class PassCheck:
    ok: bool
    member: HubMember | None = None
    status: int = 200
    message: str = ""


_REFUSED = PassCheck(False, status=401, message="That isn't a valid GTM Hub pass for this dashboard.")
_keys: dict[str, tuple[float, dict[str, Ed25519PublicKey]]] = {}
_keys_lock = threading.Lock()


def forget_hub_keys() -> None:
    """For tests."""
    with _keys_lock:
        _keys.clear()


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirects)


def _fetch_keys(hub_url: str) -> dict[str, Ed25519PublicKey]:
    req = urllib.request.Request(hub_url.rstrip("/") + "/api/auth/jwks", headers={"Accept": "application/json"})
    with _opener.open(req, timeout=5) as res:
        if res.status != 200:
            raise RuntimeError(f"the hub answered HTTP {res.status} for its keys")
        body = json.load(res)
    keys: dict[str, Ed25519PublicKey] = {}
    for key in body.get("keys") or []:
        if key.get("kid") and key.get("kty") == "OKP" and key.get("crv") == "Ed25519" and key.get("x"):
            keys[key["kid"]] = Ed25519PublicKey.from_public_bytes(_b64(key["x"]))
    return keys


def _hub_key(hub_url: str, kid: str) -> Ed25519PublicKey | None:
    def fresh_enough(entry: tuple[float, dict[str, Ed25519PublicKey]] | None) -> bool:
        if not entry:
            return False
        age = time.monotonic() - entry[0]
        return age < KEYS_TTL_SECONDS and (kid in entry[1] or age < REFETCH_SECONDS)

    known = _keys.get(hub_url)
    if fresh_enough(known):
        return known[1].get(kid)  # type: ignore[index]
    with _keys_lock:
        known = _keys.get(hub_url)
        if fresh_enough(known):
            return known[1].get(kid)  # type: ignore[index]
        try:
            keys = _fetch_keys(hub_url)
        except Exception:
            # A hub restart shouldn't stop calls it already signed, while its keys are known.
            if known and kid in known[1]:
                return known[1][kid]
            raise
        _keys[hub_url] = (time.monotonic(), keys)
        return keys.get(kid)


def _decode(part: str) -> dict[str, Any] | None:
    try:
        value = json.loads(_b64(part))
    except Exception:
        return None
    return value if isinstance(value, dict) else None


_PASS_SHAPE = re.compile(r"^Bearer\s+eyJ[\w-]+\.[\w-]+\.[\w-]+$", re.IGNORECASE)


def looks_like_pass(authorization: str | None) -> bool:
    """True when an Authorization header carries a signed token (a hub pass) rather than one of the app's own."""
    return bool(_PASS_SHAPE.match((authorization or "").strip()))


def verify_hub_pass(authorization: str | None, *, app: str, hub_url: str) -> PassCheck:
    """Who a call through the hub is for. The hub checked their access a moment ago, so there is nobody else to ask.

    app: this dashboard's slug in the hub (gtm-hub src/lib/dashboards.ts). hub_url: where the hub's keys are read,
    HUB_INTERNAL_URL on gtm-apps-1, else HUB_URL. Blocking (it may read the hub's keys): call it from a thread in
    async code, as add_to_starlette does.
    """
    if not looks_like_pass(authorization):
        return _REFUSED
    head, payload, signature = re.sub(r"^Bearer\s+", "", (authorization or "").strip(), flags=re.IGNORECASE).split(".")
    header = _decode(head)
    if not header or header.get("alg") != "EdDSA" or not isinstance(header.get("kid"), str):
        return _REFUSED
    try:
        key = _hub_key(hub_url, header["kid"])
    except Exception as err:
        log.error("[gtm-mcp] couldn't read the hub's keys: %s", err)
        return PassCheck(False, status=503, message="This dashboard couldn't check the pass with GTM Hub. Try again shortly.")
    if key is None:
        return _REFUSED
    try:
        key.verify(_b64(signature), f"{head}.{payload}".encode())
    except (InvalidSignature, ValueError):
        return _REFUSED
    claims = _decode(payload)
    now = time.time()
    if (
        not claims
        or claims.get("use") != PASS_USE
        or claims.get("aud") != f"gtm:{app}"
        or not _is_number(claims.get("exp"))
        or not _is_number(claims.get("iat"))
        or claims["exp"] + SKEW_SECONDS <= now
        or claims["iat"] - SKEW_SECONDS > now
        or claims["exp"] - claims["iat"] > MAX_PASS_SECONDS
        or not isinstance(claims.get("sub"), str)
        or not claims["sub"]
        or not isinstance(claims.get("email"), str)
        or not claims["email"]
    ):
        return _REFUSED
    name = claims.get("name") if isinstance(claims.get("name"), str) and claims.get("name") else claims["email"]
    role: Literal["admin", "user"] = "admin" if claims.get("role") == "admin" else "user"
    return PassCheck(True, member=HubMember(id=claims["sub"], email=claims["email"], name=name, role=role))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


_member: contextvars.ContextVar[HubMember] = contextvars.ContextVar("gtm_hub_member")


def current_member() -> HubMember:
    """Who the tool call that is running is for. Only inside a call through the hub."""
    try:
        return _member.get()
    except LookupError:
        raise RuntimeError("current_member() is only known inside a tool call through GTM Hub") from None


# ── What a tool does ───────────────────────────────────────────────────────────

Level = Literal["read", "change", "spend", "outside", "delete"]
"""read: looks something up. change: changes something inside the app. spend: costs money. outside: reaches people or
a public site (publish, send, push). delete: can't simply be put back. The hub holds the last two for a yes."""


def rule(arg: str, level: Level, *, is_: Any = ..., given: bool | None = None) -> dict[str, Any]:
    """An exception to a tool's level, by argument: arg is a name or a path with * for every item ("items.*.ghost").
    is_: it has exactly this value. given: it is (or isn't) there at all."""
    out: dict[str, Any] = {"arg": arg, "level": level}
    if is_ is not ...:
        out["is"] = is_
    if given is not None:
        out["given"] = given
    return out


def level(value: Level, *, when: list[dict[str, Any]] | None = None, preview: dict[str, Any] | None = None) -> dict[str, Any]:
    """A tool's meta: its level, with exceptions by argument (the first that matches decides), and for one the hub holds,
    a read-only call that shows what it would do: another tool ({"tool": "check"}) or the same with other arguments
    ({"args": {"dryRun": True}})."""
    body: dict[str, Any] = {"level": value}
    if when:
        body["when"] = when
    if preview:
        body["preview"] = preview
    return {"gtm/level": body}


def cost(usd: float) -> dict[str, float]:
    """A result's meta: what the call cost, in dollars."""
    return {"gtm/costUsd": round(usd, 6)}


def with_cost(result: str | CallToolResult, usd: float) -> CallToolResult:
    """A tool's answer with what it cost, for the hub's monthly limit."""
    if isinstance(result, str):
        result = CallToolResult(content=[TextContent(type="text", text=result)])
    return result.model_copy(update={"meta": {**(result.meta or {}), **cost(usd)}})


# ── The server ─────────────────────────────────────────────────────────────────

_level = level


class HubMcp:
    """A dashboard's MCP server for the hub.

    hub = HubMcp(MCPServer("my-dashboard", instructions=...), app="my-dashboard", hub_url=HUB_INTERNAL_URL or HUB_URL)

    @hub.tool(level="read", title="Find leads")
    def find_leads(query: str) -> str: ...
    """

    def __init__(self, server: MCPServer, *, app: str, hub_url: str, path: str = "/api/mcp") -> None:
        self.server, self.app, self.hub_url, self.path = server, app, hub_url, path
        self._asgi: Any = None
        self._lock = threading.Lock()

    def tool(
        self,
        *,
        level: Level,
        when: list[dict[str, Any]] | None = None,
        preview: dict[str, Any] | None = None,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        annotations: Any = None,
        structured_output: bool | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Registers a tool with its level. A plain function runs in a worker thread (with the member it is for),
        so a slow query holds up neither the server nor the app's other requests."""

        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            target = fn
            if not inspect.iscoroutinefunction(fn):

                @functools.wraps(fn)
                async def in_thread(*args: Any, **kwargs: Any) -> Any:
                    return await anyio.to_thread.run_sync(contextvars.copy_context().run, functools.partial(fn, *args, **kwargs))

                target = in_thread
            self.server.add_tool(
                target,
                name=name,
                title=title,
                description=description,
                annotations=annotations,
                meta=_level(level, when=when, preview=preview),
                structured_output=structured_output,
            )
            return fn

        return register

    def asgi(self) -> Any:
        """The MCP server as an ASGI app at self.path: stateless, JSON answers, one request at a time per call."""
        with self._lock:
            if self._asgi is None:
                self._asgi = self.server.streamable_http_app(
                    streamable_http_path=self.path,
                    stateless_http=True,
                    json_response=True,
                    # Every request needs a hub pass and nothing rides on cookies, so a rebound page has nothing to use;
                    # the Host check would refuse the hub's internal addresses (http://crawldoctor:8000).
                    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
                )
            return self._asgi


def _refusal(check: PassCheck) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    body = json.dumps({"jsonrpc": "2.0", "error": {"code": -32001, "message": check.message}, "id": None}).encode()
    return check.status, [(b"content-type", b"application/json"), (b"cache-control", b"no-store")], body


class _HubEndpoint:
    """ASGI: checks the pass, then hands the request to the MCP server with the member set. A class, so Starlette's
    Route takes it as an ASGI app and not as a request handler."""

    def __init__(self, hub: HubMcp) -> None:
        self.hub = hub

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        check = await anyio.to_thread.run_sync(functools.partial(verify_hub_pass, headers.get("authorization"), app=self.hub.app, hub_url=self.hub.hub_url))
        if not check.ok:
            status, out_headers, body = _refusal(check)
            await send({"type": "http.response.start", "status": status, "headers": out_headers})
            await send({"type": "http.response.body", "body": body})
            return
        token = _member.set(check.member)  # type: ignore[arg-type]
        try:
            # The pass is for this call only: the server doesn't need to see it.
            inner = {**scope, "headers": [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"authorization"]}
            await self.hub.asgi()(inner, receive, send)
        finally:
            _member.reset(token)


def add_to_starlette(app: Any, hub: HubMcp) -> None:
    """Serves the server at hub.path in a FastAPI or Starlette app. Call it before the app starts: it joins the app's
    lifespan (the MCP server's session manager runs while the app does) and goes first in its routes, ahead of any
    catch-all."""
    from starlette.routing import Route

    hub.asgi()
    app.router.routes.insert(0, Route(hub.path, _HubEndpoint(hub), methods=["POST", "GET", "DELETE"]))
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(the_app: Any):  # type: ignore[no-untyped-def]
        async with hub.server.session_manager.run():
            async with original(the_app) as state:
                yield state

    app.router.lifespan_context = lifespan


def flask_blueprint(hub: HubMcp, *, timeout: float = 600) -> Any:
    """Serves the server at hub.path in a Flask app (app.register_blueprint(flask_blueprint(hub))).

    The MCP library is async and Flask is not, so one event loop per process (a daemon thread, started by the first
    call so it runs in the gunicorn worker and not its parent) serves MCP, and the view hands each request to it and
    waits. Tools written as plain functions run in worker threads, so a slow one holds up only its own gunicorn
    thread. Shown on 20 Dec 2026 under gunicorn with 1 worker and 8 threads, as MAXDAR and dev.to run.
    """
    from flask import Blueprint, Response, request

    state: dict[str, Any] = {}
    lock = threading.Lock()

    def loop() -> asyncio.AbstractEventLoop:
        with lock:
            if "loop" not in state:
                hub.asgi()
                the_loop, ready = asyncio.new_event_loop(), threading.Event()

                async def serve() -> None:
                    async with hub.server.session_manager.run():
                        ready.set()
                        await asyncio.Event().wait()

                threading.Thread(target=lambda: the_loop.run_until_complete(serve()), daemon=True, name="gtm-mcp").start()
                if not ready.wait(10):
                    raise RuntimeError("the MCP server didn't start")
                state["loop"] = the_loop
            return state["loop"]

    async def handle(scope: dict[str, Any], body: bytes, member: HubMember) -> dict[str, Any]:
        _member.set(member)
        out: dict[str, Any] = {"status": 500, "headers": [], "body": b""}
        given = False

        async def receive() -> dict[str, Any]:
            nonlocal given
            if not given:
                given = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                out["status"], out["headers"] = message["status"], message.get("headers", [])
            elif message["type"] == "http.response.body":
                out["body"] += message.get("body", b"")

        await hub.asgi()(scope, receive, send)
        return out

    bp = Blueprint("gtm_mcp", __name__)

    @bp.route(hub.path, methods=["POST", "GET", "DELETE"])
    def mcp() -> Any:
        check = verify_hub_pass(request.headers.get("Authorization"), app=hub.app, hub_url=hub.hub_url)
        if not check.ok:
            status, headers, body = _refusal(check)
            return Response(body, status, [(k.decode(), v.decode()) for k, v in headers])
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": request.scheme,
            "path": hub.path,
            "raw_path": hub.path.encode(),
            "query_string": request.query_string,
            "root_path": "",
            "client": (request.remote_addr or "", 0),
            "server": (request.host.split(":")[0], 0),
            "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in request.headers if k.lower() != "authorization"],
        }
        out = asyncio.run_coroutine_threadsafe(handle(scope, request.get_data(), check.member), loop()).result(timeout=timeout)  # type: ignore[arg-type]
        headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in out["headers"] if k.lower() not in (b"content-length", b"transfer-encoding")]
        return Response(out["body"], out["status"], headers)

    return bp
