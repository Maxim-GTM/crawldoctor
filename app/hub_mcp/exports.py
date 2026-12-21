"""CSV exports for Claude: a link the export tool signs, and the route that serves it.

The file is the screens' own export (the same functions and columns). The link names the member it was
made for and works for mcp_export_link_minutes; each download asks the hub again whether that member
still has access, as personal API keys do, and runs on Claude's own connections, one at a time per
worker, so a large export never holds up tracking or the dashboard.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import secrets
import threading
import time
from datetime import datetime
from typing import Any, Iterator, Optional

import structlog
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from app.config import settings
from app.hub_mcp.runtime import db_session
from app.services import hub

logger = structlog.get_logger()

KINDS = ("leads", "journeys", "visits", "events")
PATH = "/api/mcp/export"

router = APIRouter()
_one_at_a_time = threading.BoundedSemaphore(1)


def _key() -> bytes:
    # A key of its own, derived from the app's secret, so an export link can never pass as a sign-in token.
    return hmac.new(settings.secret_key.encode(), b"crawldoctor mcp export link", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def sign(kind: str, member_id: str, filters: dict[str, Any], now: Optional[float] = None) -> tuple[str, int]:
    expires = int((now or time.time()) + settings.mcp_export_link_minutes * 60)
    body = _b64(json.dumps({"k": kind, "m": member_id, "f": filters, "x": expires, "n": secrets.token_hex(4)}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}", expires


def read(token: str, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The link's contents, or None when it isn't one of ours or has run out."""
    body, _, sig = token.partition(".")
    if not body or not sig:
        return None
    want = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(want, sig):
        return None
    try:
        claims = json.loads(_unb64(body))
    except ValueError:
        return None
    if not isinstance(claims, dict) or claims.get("k") not in KINDS or not isinstance(claims.get("m"), str):
        return None
    if not isinstance(claims.get("x"), int) or claims["x"] <= (now or time.time()):
        return None
    return claims


def link(token: str) -> str:
    return f"{settings.app_public_url.rstrip('/')}{PATH}/{token}"


def _day(value: Optional[str], end: bool = False) -> Optional[datetime]:
    if not value:
        return None
    d = datetime.strptime(value, "%Y-%m-%d")
    return d.replace(hour=23, minute=59, second=59) if end else d


def rows(kind: str, f: dict[str, Any], db: Any) -> Iterator[dict[str, Any]]:
    """The screens' export rows (app/api/analytics.py) for one kind."""
    from datetime import timezone

    from app.api.analytics import analytics_service

    if kind in ("visits", "events"):
        # As the Overview's exports: naive UTC days.
        get = analytics_service.get_all_visits_for_export if kind == "visits" else analytics_service.get_all_events_for_export
        yield from get(db, start_date=_day(f.get("start")), end_date=_day(f.get("end"), end=True))
        return
    start = _day(f.get("start"))
    end = _day(f.get("end"), end=True)
    start = start.replace(tzinfo=timezone.utc) if start else None
    end = end.replace(tzinfo=timezone.utc) if end else None
    if kind == "leads":
        yield from analytics_service.export_leads(
            db, q=f.get("q"), captured_path=f.get("captured_path"), source=f.get("source"), medium=f.get("medium"),
            campaign=f.get("campaign"), start_date=start, end_date=end,
        )
    else:
        yield from analytics_service.export_journey_summaries(
            db, target_path=f.get("target_path"), with_captured_only=bool(f.get("captured_only")), start_date=start,
            end_date=end, source=f.get("source"), campaign=f.get("campaign"), sort=f.get("sort"), order=f.get("order"),
        )


def _csv(kind: str, f: dict[str, Any]) -> Iterator[str]:
    # Taken here, not in the route: a response that is never read then holds nothing.
    if not _one_at_a_time.acquire(timeout=60):
        yield "Another export was being downloaded for over a minute. Try again shortly.\n"
        return
    try:
        with db_session() as db:
            out = io.StringIO()
            writer: Optional[csv.DictWriter] = None
            count = 0
            for row in rows(kind, f, db):
                if writer is None:
                    writer = csv.DictWriter(out, fieldnames=list(row.keys()))
                    writer.writeheader()
                writer.writerow(row)
                count += 1
                if out.tell() > 16384:
                    yield out.getvalue()
                    out.seek(0)
                    out.truncate(0)
            if out.tell():
                yield out.getvalue()
            logger.info("Claude export downloaded", kind=kind, rows=count)
    finally:
        _one_at_a_time.release()


def busy() -> bool:
    return _one_at_a_time._value == 0  # type: ignore[attr-defined]


@router.get(PATH + "/{token}")
async def download(token: str):
    claims = read(token)
    if not claims:
        # 410, not 404: the app's 404 handler would replace this message with its own.
        raise HTTPException(status_code=410, detail="This export link isn't valid or has run out. Ask Claude for a new one.")
    try:
        await hub.verify_member(claims["m"])
    except hub.MemberForbidden as e:
        raise HTTPException(status_code=403, detail=f"Refused: {e}.")
    except hub.HubUnavailable:
        raise HTTPException(status_code=503, detail="CrawlDoctor couldn't check access with GTM Hub. Try again shortly.")
    if busy():
        raise HTTPException(status_code=429, detail="Another export is being downloaded. Try again in a minute.")
    f = claims.get("f") or {}
    name = f"crawldoctor_{claims['k']}_{f.get('start') or 'all'}_to_{f.get('end') or 'all'}.csv"
    # A sync generator: Starlette reads it in a worker thread, never on the tracker's event loop.
    return StreamingResponse(_csv(claims["k"], f), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename={name}", "Cache-Control": "no-store"})
