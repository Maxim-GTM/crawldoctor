"""Personal API keys (X-API-Key) work only while their owner has access in the GTM Hub.

No server, network or Postgres needed: the hub is an httpx mock transport, the database SQLite.
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool, StaticPool

from app.config import Settings
from app.database import get_db
from app.models.user import User
from app.services import hub
from app.services.auth import AuthService
from app.utils.auth import get_current_user

HUB_ID = "hubuser123"
KEY = "key-of-sam"
TOKEN = "service-token"
RealClient = httpx.AsyncClient  # the fake_hub fixture replaces it for hub.py (the same module)


class FakeHub:
    """Answers GET /api/sso/member with whatever `answer` is; counts the questions."""

    def __init__(self):
        self.requests = []
        self.yes()

    def yes(self):
        self.answer = lambda request: httpx.Response(
            200, json={"user": {"id": request.url.params["user"], "email": "sam@getmaxim.ai", "role": "user"}, "app": "crawldoctor"}
        )

    def no(self, reason="removed"):
        self.answer = lambda request: httpx.Response(403, json={"error": "forbidden", "reason": reason})

    def status(self, code, body=None, **kw):
        self.answer = lambda request: httpx.Response(code, json=body, **kw) if body is not None else httpx.Response(code, **kw)

    def down(self, error=httpx.ConnectError):
        def refuse(request):
            raise error("hub is down", request=request)
        self.answer = refuse

    async def handle(self, request):
        self.requests.append(request)
        result = self.answer(request)
        return await result if asyncio.iscoroutine(result) else result


@pytest.fixture
def clock(monkeypatch):
    """hub.py's clock, moved by hand (the real time.monotonic also drives asyncio)."""
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(hub, "time", SimpleNamespace(monotonic=lambda: now.value))
    return now


@pytest.fixture
def fake_hub(monkeypatch):
    fake = FakeHub()
    monkeypatch.setattr(
        hub.httpx, "AsyncClient", lambda **kw: RealClient(transport=httpx.MockTransport(fake.handle), **kw)
    )
    monkeypatch.setattr(hub, "_members", {})
    monkeypatch.setattr(hub, "_member_checks", {})
    monkeypatch.setattr(hub.settings, "hub_sso_disabled", False)
    monkeypatch.setattr(hub.settings, "hub_url", "https://hub.example.com")
    monkeypatch.setattr(hub.settings, "hub_internal_url", "http://hub:3000/")
    monkeypatch.setattr(hub.settings, "hub_app_slug", "crawldoctor")
    monkeypatch.setattr(hub.settings, "hub_service_token", TOKEN)
    monkeypatch.setattr(hub.settings, "app_public_url", "https://crawldoctor.example.com")
    return fake


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    User.__table__.create(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    session.add(User(username="sam", email="sam@getmaxim.ai", hashed_password="x", is_active=True,
                     api_key=KEY, hub_user_id=HUB_ID))
    session.add(User(username="old", email="old@getmaxim.ai", hashed_password="x", is_active=True,
                     api_key="key-from-before"))
    session.commit()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def api(db, fake_hub, clock):
    """GET /whoami behind the real get_current_user; call it with an X-API-Key (or other headers)."""
    app = FastAPI()

    @app.get("/whoami")
    async def whoami(user: User = Depends(get_current_user)):
        return {"username": user.username}

    app.dependency_overrides[get_db] = lambda: db

    async def call(key=KEY, **headers):
        async with RealClient(app=app, base_url="http://test") as client:
            return await client.get("/whoami", headers={**({"X-API-Key": key} if key else {}), **headers})

    return call


# ---- allowed, refused ------------------------------------------------------

@pytest.mark.asyncio
async def test_key_works_while_its_owner_has_access(api, fake_hub):
    r = await api()

    assert (r.status_code, r.json()) == (200, {"username": "sam"})
    (asked,) = fake_hub.requests
    assert str(asked.url) == f"http://hub:3000/api/sso/member?app=crawldoctor&user={HUB_ID}"
    assert asked.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, words", [
    ("removed", "account was removed"),
    ("blocked", "blocked"),
    ("no_access", "no longer have access"),
    ("paused", "paused"),
    ("something new", "refused their access"),
])
async def test_key_of_someone_without_access_is_refused(api, fake_hub, reason, words):
    fake_hub.no(reason)
    r = await api()
    assert r.status_code == 403
    assert words in r.json()["detail"]


@pytest.mark.asyncio
async def test_removed_member_loses_a_working_key_within_a_minute(api, fake_hub, clock):
    assert (await api()).status_code == 200
    fake_hub.no("removed")

    clock.value += hub.MEMBER_YES_TTL_SECONDS - 1
    assert (await api()).status_code == 200  # the cached yes
    assert len(fake_hub.requests) == 1

    clock.value += 1
    assert (await api()).status_code == 403
    assert len(fake_hub.requests) == 2


@pytest.mark.asyncio
async def test_access_given_back_works_after_the_short_no(api, fake_hub, clock):
    fake_hub.no("no_access")
    assert (await api()).status_code == 403
    fake_hub.yes()

    clock.value += hub.MEMBER_NO_TTL_SECONDS - 1
    assert (await api()).status_code == 403
    assert len(fake_hub.requests) == 1  # a refused key can't be used to flood the hub

    clock.value += 1
    assert (await api()).status_code == 200


@pytest.mark.asyncio
async def test_unknown_key_is_401_and_never_reaches_the_hub(api, fake_hub):
    r = await api(key="nope")
    assert r.status_code == 401
    assert fake_hub.requests == []


@pytest.mark.asyncio
async def test_deactivated_user_is_still_refused(api, db, fake_hub):
    db.query(User).filter(User.username == "sam").update({"is_active": False})
    db.commit()
    assert (await api()).status_code == 401
    assert fake_hub.requests == []


@pytest.mark.asyncio
async def test_bearer_token_still_works_next_to_a_refused_key(api, db, fake_hub):
    fake_hub.no("removed")
    user = db.query(User).filter(User.username == "old").one()
    token = AuthService().create_access_token({"sub": str(user.id)})
    r = await api(Authorization=f"Bearer {token}")
    assert (r.status_code, r.json()) == (200, {"username": "old"})
    # On its own a token never involves the hub's member check.
    fake_hub.requests.clear()
    assert (await api(key=None, Authorization=f"Bearer {token}")).status_code == 200
    assert fake_hub.requests == []


# ---- keys from before hub_user_id, and sign-in -----------------------------

@pytest.mark.asyncio
async def test_key_from_before_works_again_after_one_sign_in(api, db, fake_hub):
    r = await api(key="key-from-before")
    assert r.status_code == 403
    assert "once, signed in through the hub (https://crawldoctor.example.com)" in r.json()["detail"]
    assert fake_hub.requests == []

    await AuthService().sync_hub_user(db, {"id": "hub-old", "email": "old@getmaxim.ai", "name": "Old", "role": "user"})

    assert (await api(key="key-from-before")).status_code == 200
    assert fake_hub.requests[-1].url.params["user"] == "hub-old"


@pytest.mark.asyncio
async def test_sign_in_stores_the_hub_id(db, fake_hub):
    auth = AuthService()
    new = await auth.sync_hub_user(db, {"id": "hub-new", "email": "new@getmaxim.ai", "name": "New", "role": "user"})
    assert new.hub_user_id == "hub-new"

    # Signing in again keeps the key; so does an answer without an id.
    again = await auth.sync_hub_user(db, {"id": HUB_ID, "email": "sam@getmaxim.ai", "name": "Sam", "role": "user"})
    assert (again.hub_user_id, again.api_key) == (HUB_ID, KEY)
    again = await auth.sync_hub_user(db, {"email": "sam@getmaxim.ai", "name": "Sam", "role": "user"})
    assert (again.hub_user_id, again.api_key) == (HUB_ID, KEY)


@pytest.mark.asyncio
async def test_someone_new_on_an_old_address_does_not_revive_the_old_key(api, db, fake_hub):
    user = await AuthService().sync_hub_user(db, {"id": "another-sam", "email": "sam@getmaxim.ai", "name": "Sam", "role": "user"})
    assert user.hub_user_id == "another-sam"
    assert user.api_key != KEY
    assert (await api()).status_code == 401


# ---- the hub can't answer --------------------------------------------------

OUTAGES = {
    "refused": lambda h: h.down(),
    "timeout": lambda h: h.down(httpx.ReadTimeout),
    "502": lambda h: h.status(502),
    "redirect": lambda h: h.status(302, headers={"location": "https://hub.example.com/login"}),
    "403 from a proxy": lambda h: h.status(403, text="error code: 1010"),
    "wrong token": lambda h: h.status(401, {"error": "unauthorized"}),
    "hub has no token": lambda h: h.status(503, {"error": "not_enabled"}),
    "unknown app": lambda h: h.status(404, {"error": "unknown_app"}),
    "200 without a user": lambda h: h.status(200, {"app": "crawldoctor"}),
    "200 about someone else": lambda h: h.status(200, {"user": {"id": "someone-else"}}),
    "200 not json": lambda h: h.status(200, text="<html>"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", OUTAGES)
async def test_hub_without_an_answer_fails_closed(api, fake_hub, outage):
    OUTAGES[outage](fake_hub)
    r = await api()
    assert r.status_code == 503
    assert "Try again shortly" in r.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", ["refused", "timeout", "502"])
async def test_recent_yes_survives_a_hub_restart_but_not_for_long(api, fake_hub, clock, outage):
    assert (await api()).status_code == 200
    OUTAGES[outage](fake_hub)

    clock.value += hub.MEMBER_OUTAGE_GRACE_SECONDS - 1
    assert (await api()).status_code == 200
    assert len(fake_hub.requests) == 2  # it did ask

    clock.value += 1
    assert (await api()).status_code == 503  # honouring the old yes didn't renew it


@pytest.mark.asyncio
async def test_outage_after_a_no_does_not_bring_back_the_older_yes(api, fake_hub, clock):
    assert (await api()).status_code == 200
    clock.value += hub.MEMBER_YES_TTL_SECONDS
    fake_hub.no("removed")
    assert (await api()).status_code == 403

    fake_hub.down()
    clock.value += hub.MEMBER_NO_TTL_SECONDS
    assert (await api()).status_code == 503


@pytest.mark.asyncio
async def test_without_a_service_token_keys_are_503_and_the_hub_is_not_asked(api, fake_hub, monkeypatch):
    monkeypatch.setattr(hub.settings, "hub_service_token", " ")
    assert (await api()).status_code == 503
    assert fake_hub.requests == []


def test_service_token_setting_is_optional_and_unprefixed(monkeypatch):
    monkeypatch.delenv("HUB_SERVICE_TOKEN", raising=False)
    assert Settings(_env_file=None).hub_service_token == ""
    monkeypatch.setenv("HUB_SERVICE_TOKEN", "abc")
    assert Settings(_env_file=None).hub_service_token == "abc"


@pytest.mark.asyncio
async def test_local_development_skips_the_hub(api, fake_hub, monkeypatch):
    monkeypatch.setattr(hub.settings, "hub_sso_disabled", True)
    monkeypatch.setattr(hub.settings, "hub_service_token", "")
    assert (await api()).status_code == 200
    assert (await api(key="key-from-before")).status_code == 200  # no hub id needed either
    assert fake_hub.requests == []


# ---- the event loop and the connection pool --------------------------------

@pytest.mark.asyncio
async def test_slow_hub_does_not_hold_up_other_requests_and_is_asked_once(api, fake_hub):
    release = asyncio.Event()

    async def slowly(request):
        await release.wait()
        return httpx.Response(200, json={"user": {"id": HUB_ID}})

    fake_hub.answer = slowly
    waiting = [asyncio.create_task(api()) for _ in range(5)]
    while not fake_hub.requests:
        await asyncio.sleep(0)

    # With five requests stuck on the hub, the loop still serves others (as it must /track/event).
    assert (await asyncio.wait_for(api(key="nope"), 2)).status_code == 401
    assert not any(t.done() for t in waiting)

    waiting.pop().cancel()  # one client hangs up; the others still get their answer
    release.set()
    assert [r.status_code for r in await asyncio.gather(*waiting)] == [200] * 4
    assert len(fake_hub.requests) == 1


@pytest.mark.asyncio
async def test_hub_that_trickles_is_cut_off(api, fake_hub, monkeypatch):
    monkeypatch.setattr(hub, "MEMBER_TIMEOUT_SECONDS", 0.05)

    async def never(request):
        await asyncio.sleep(30)

    fake_hub.answer = never
    r = await asyncio.wait_for(api(), 5)
    assert r.status_code == 503


@pytest.mark.asyncio
async def test_no_database_connection_is_held_while_the_hub_is_asked(tmp_path, fake_hub, clock):
    engine = create_engine(f"sqlite:///{tmp_path}/t.db")
    User.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    db.add(User(username="sam", email="sam@getmaxim.ai", hashed_password="x", is_active=True,
                api_key=KEY, hub_user_id=HUB_ID))
    db.commit()
    held = []
    out = []
    event.listen(engine, "checkout", lambda *_: out.append(1))
    event.listen(engine, "checkin", lambda *_: out.pop())
    answer = fake_hub.answer

    def check(request):
        held.append(len(out))
        return answer(request)

    fake_hub.answer = check
    user = await AuthService().authenticate_api_key(db, KEY)
    assert user.username == "sam"
    assert held == [0]
    db.close()
    engine.dispose()


@pytest.mark.asyncio
async def test_requests_that_waited_together_do_not_empty_the_pool(tmp_path, fake_hub, clock):
    """Waking them all at once froze the event loop for the pool timeout (60 s in production)."""
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"check_same_thread": False},
                           poolclass=QueuePool, pool_size=2, max_overflow=0, pool_timeout=5)
    User.__table__.create(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(User(username="sam", email="sam@getmaxim.ai", hashed_password="x", is_active=True,
                    api_key=KEY, hub_user_id=HUB_ID))
        db.commit()

    def pooled_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.dependency_overrides[get_db] = pooled_db

    @app.get("/report")
    async def report(user: User = Depends(get_current_user), db=Depends(get_db)):
        return {"users": db.query(User).count()}  # blocks the loop, like the analytics routes

    release = asyncio.Event()

    async def slowly(request):
        await release.wait()
        return httpx.Response(200, json={"user": {"id": HUB_ID}})

    fake_hub.answer = slowly
    async with RealClient(app=app, base_url="http://test") as client:
        waiting = [asyncio.create_task(client.get("/report", headers={"X-API-Key": KEY})) for _ in range(20)]
        await asyncio.sleep(0.3)
        assert len(fake_hub.requests) == 1
        release.set()
        started = asyncio.get_running_loop().time()
        responses = await asyncio.gather(*waiting)

    assert [r.status_code for r in responses] == [200] * 20
    assert asyncio.get_running_loop().time() - started < 2
    engine.dispose()


def test_tracking_routes_do_not_use_api_key_sign_in():
    from app.api.tracking import router

    def dependencies(dependant):
        for d in dependant.dependencies:
            yield d.call
            yield from dependencies(d)

    assert router.routes
    for route in router.routes:
        assert get_current_user not in set(dependencies(route.dependant)), route.path


def test_migration_adds_the_column_after_the_previous_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(__file__).resolve().parent.parent / "alembic.ini")))
    (head,) = script.get_heads()
    path = [rev.revision for rev in script.iterate_revisions(head, "d7e8f9a0b1c2")]
    assert "f9a0b1c2d3e4" in path
