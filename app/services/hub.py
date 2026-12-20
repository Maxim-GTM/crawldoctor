"""GTM Hub single sign-on: ask the hub who the browser's session belongs to, and whether the owner
of a personal API key may still use CrawlDoctor."""
import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import httpx
import structlog

from app.config import settings

logger = structlog.get_logger()

VERIFY_TIMEOUT_SECONDS = 5.0
CACHE_TTL_SECONDS = 60
CACHE_MAX_ENTRIES = 1000

# verify_member() (personal API keys). A yes is reused for a minute and a no for a few seconds, so
# access given back works again almost at once.
MEMBER_TIMEOUT_SECONDS = 3.0
MEMBER_YES_TTL_SECONDS = 60
MEMBER_NO_TTL_SECONDS = 10
# While the hub can't answer, keys fail closed, except that a yes it gave in the last 5 minutes
# still counts: a hub deploy or restart then doesn't break an export that is running. The price:
# someone removed just before the hub goes down keeps their key for at most those 5 minutes.
MEMBER_OUTAGE_GRACE_SECONDS = 300
# Pause between two requests that waited for the same answer (see verify_member()).
MEMBER_TURN_SECONDS = 0.005

# Identity used for every request when HUB_SSO_DISABLED=true (local development only).
DEV_USER = {"id": "dev", "email": "dev@localhost", "name": "Local dev", "image": None, "role": "admin"}


class HubUnavailable(Exception):
    """The hub gave no usable answer; callers must fail closed."""


class MemberForbidden(Exception):
    """The hub says this member may not use CrawlDoctor; str() is the reason in words."""


@dataclass
class HubSession:
    """Hub verdict: 200 (allowed), 401 (not signed in) or 403 (signed in, no access to this app)."""
    status: int
    user: Optional[Dict[str, Any]] = None


# SHA-256 of the forwarded cookies -> (expires_at, session). Positive answers only.
_cache: Dict[str, Tuple[float, HubSession]] = {}

# Hub user id -> (asked_at, refusal): the hub's last answer, where no refusal (None) is a yes. Ids
# only come from our own users table, so this can't outgrow it.
_members: Dict[str, Tuple[float, Optional[str]]] = {}


@dataclass
class _MemberCheck:
    """A question to the hub being asked right now, shared by every request waiting for it."""
    task: "asyncio.Task[None]"
    turn: asyncio.Lock = field(default_factory=asyncio.Lock)


# Hub user id -> the check in progress.
_member_checks: Dict[str, _MemberCheck] = {}

_FORBIDDEN_REASONS = {
    "removed": "their GTM Hub account was removed",
    "blocked": "they are blocked in the GTM Hub",
    "domain": "their account isn't on the Workspace domain",
    "no_access": "they no longer have access to CrawlDoctor in the GTM Hub",
    "paused": "CrawlDoctor is paused in the GTM Hub",
}


def hub_url() -> str:
    return settings.hub_url.rstrip("/")


def hub_internal_url() -> str:
    """Where this server calls the hub (HUB_INTERNAL_URL, else HUB_URL). Browsers always get hub_url()."""
    return (settings.hub_internal_url.strip() or settings.hub_url).rstrip("/")


def login_url(path: str = "/") -> str:
    """Hub login URL that sends the browser back to `path` on this app afterwards."""
    # Only same-app paths: "//host" or "/\host" would point browsers at another site.
    if not path.startswith("/") or path.startswith("//") or path.startswith("/\\"):
        path = "/"
    next_url = settings.app_public_url.rstrip("/") + path
    return f"{hub_url()}/login?next={quote(next_url, safe='')}"


def no_access_url() -> str:
    return f"{hub_url()}/no-access?app={quote(settings.hub_app_slug, safe='')}"


def signout_url() -> str:
    return f"{hub_url()}/signout"


def hub_cookies(raw_cookie_header: str) -> str:
    """Keep only the Better Auth cookies, byte-for-byte (the session token is signed)."""
    kept = []
    for part in (raw_cookie_header or "").split(";"):
        part = part.strip()
        if "better-auth." in part.split("=", 1)[0]:
            kept.append(part)
    return "; ".join(kept)


def _remember(key: str, session: HubSession) -> None:
    now = time.monotonic()
    for stale in [k for k, (expires_at, _) in _cache.items() if expires_at <= now]:
        del _cache[stale]
    while len(_cache) >= CACHE_MAX_ENTRIES:
        del _cache[next(iter(_cache))]
    _cache[key] = (now + CACHE_TTL_SECONDS, session)


async def verify(raw_cookie_header: str) -> HubSession:
    """Ask the hub whether this browser may use CrawlDoctor. Raises HubUnavailable on any failure."""
    if settings.hub_sso_disabled:
        return HubSession(status=200, user=dict(DEV_USER))

    cookies = hub_cookies(raw_cookie_header)
    if not cookies:
        return HubSession(status=401)

    key = hashlib.sha256(cookies.encode()).hexdigest()
    cached = _cache.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    try:
        async with httpx.AsyncClient(timeout=VERIFY_TIMEOUT_SECONDS, follow_redirects=False) as client:
            response = await client.get(
                f"{hub_internal_url()}/api/sso/verify",
                params={"app": settings.hub_app_slug},
                headers={"Cookie": cookies, "Accept": "application/json"},
            )
    except httpx.HTTPError as e:
        logger.error("GTM Hub verify request failed", error=str(e) or type(e).__name__)
        raise HubUnavailable() from e

    if response.status_code == 404:
        logger.error(
            "GTM Hub does not know this app (unknown_app); check HUB_APP_SLUG",
            app=settings.hub_app_slug,
        )
        raise HubUnavailable()
    if response.status_code not in (200, 401, 403):
        logger.error("GTM Hub verify returned an unexpected status", status_code=response.status_code)
        raise HubUnavailable()

    try:
        body = response.json()
    except ValueError as e:
        logger.error("GTM Hub verify returned invalid JSON", status_code=response.status_code)
        raise HubUnavailable() from e

    if response.status_code == 401:
        return HubSession(status=401)
    if response.status_code == 403:
        user = body.get("user") if isinstance(body, dict) else None
        return HubSession(status=403, user=user if isinstance(user, dict) else None)

    user = body.get("user") if isinstance(body, dict) else None
    if not isinstance(user, dict) or not user.get("email"):
        logger.error("GTM Hub verify returned 200 without a user email")
        raise HubUnavailable()

    session = HubSession(status=200, user=user)
    _remember(key, session)
    return session


async def verify_member(hub_user_id: str) -> None:
    """Return if this member may still use CrawlDoctor, asked without their browser.

    Raises MemberForbidden when the hub says no, and HubUnavailable when it gives no usable answer
    and there is no recent enough yes. Only awaits (never blocks the event loop): website tracking
    is served by the same loop.
    """
    if settings.hub_sso_disabled:
        return

    answer = _members.get(hub_user_id)
    if answer:
        asked_at, refusal = answer
        ttl = MEMBER_YES_TTL_SECONDS if refusal is None else MEMBER_NO_TTL_SECONDS
        if time.monotonic() - asked_at < ttl:
            if refusal is not None:
                raise MemberForbidden(refusal)
            return

    check = _member_checks.get(hub_user_id) or _start_member_check(hub_user_id)
    try:
        # Shielded: a client that hangs up must not cancel the check for the others waiting on it.
        await asyncio.shield(check.task)
    except HubUnavailable:
        # A no replaces the yes before it, so it is never undone here.
        answer = _members.get(hub_user_id)
        if not answer or answer[1] is not None or time.monotonic() - answer[0] >= MEMBER_OUTAGE_GRACE_SECONDS:
            raise
        logger.warning("GTM Hub can't confirm an API key's owner; honouring its recent yes")

    # Everyone who waited would go on in the same instant, and each then holds a database connection
    # until its response is cleaned up. More of them than the pool has would block the event loop
    # (tested with 100), so they go on one at a time, with a moment to clean up in between.
    async with check.turn:
        await asyncio.sleep(MEMBER_TURN_SECONDS)


def _start_member_check(hub_user_id: str) -> _MemberCheck:
    check = _MemberCheck(asyncio.create_task(_ask_about_member(hub_user_id)))
    _member_checks[hub_user_id] = check

    def done(task: "asyncio.Task[None]") -> None:
        _member_checks.pop(hub_user_id, None)
        if not task.cancelled():
            task.exception()  # read it, or asyncio complains when every waiter has hung up

    check.task.add_done_callback(done)
    return check


async def _ask_about_member(hub_user_id: str) -> None:
    """One GET /api/sso/member. Remembers a yes or a no; raises like verify_member()."""
    token = settings.hub_service_token.strip()
    if not token:
        logger.error("HUB_SERVICE_TOKEN isn't set, so personal API keys can't be checked with the GTM Hub")
        raise HubUnavailable()

    asked_at = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=MEMBER_TIMEOUT_SECONDS, follow_redirects=False) as client:
            # httpx's timeout is per read, so also cap the whole exchange.
            response = await asyncio.wait_for(
                client.get(
                    f"{hub_internal_url()}/api/sso/member",
                    params={"app": settings.hub_app_slug, "user": hub_user_id},
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                ),
                MEMBER_TIMEOUT_SECONDS,
            )
    except (httpx.HTTPError, asyncio.TimeoutError) as e:
        logger.error("GTM Hub member check failed", error=str(e) or type(e).__name__)
        raise HubUnavailable() from e

    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}

    user = body.get("user")
    if response.status_code == 200 and isinstance(user, dict) and user.get("id") == hub_user_id:
        _members[hub_user_id] = (asked_at, None)
        return
    # Only the hub's own answer means no: a 403 from a proxy or firewall in between is an outage.
    if response.status_code == 403 and body.get("error") == "forbidden":
        reason = _FORBIDDEN_REASONS.get(str(body.get("reason")), "the GTM Hub refused their access")
        _members[hub_user_id] = (asked_at, reason)
        raise MemberForbidden(reason)

    # 401: HUB_SERVICE_TOKEN differs from the hub's SSO_SERVICE_TOKEN. 503: the hub has none.
    # 404: it doesn't know HUB_APP_SLUG. All are for an admin to fix, never a yes.
    logger.error(
        "GTM Hub member check gave no usable answer",
        status_code=response.status_code,
        hub_error=str(body.get("error"))[:100],
    )
    raise HubUnavailable()
