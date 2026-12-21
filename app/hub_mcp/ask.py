"""Choices that belong to the person, put to them instead of filled in.

A report needs a period, and the screens each start on their own (Overview the last 7 days, the others the
last 30), so a tool called without one doesn't guess: it answers with the question and its options. Funnel
edits ask which funnel and what it ends with, and refuse to save until the call says who decided.

The shape is the one Claude Code's question tool takes: at most four questions, two to four options each,
a header of at most 12 characters, and for each option the arguments it stands for (set).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from app.hub_mcp.runtime import Refused

MAX_DAYS = 400


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime
    label: str

    @property
    def days(self) -> int:
        return (self.end.date() - self.start.date()).days + 1

    def previous(self) -> "Period":
        """The same number of days just before, as the Overview's change figures use."""
        span = self.end.date() - self.start.date()
        end = self.start.date() - timedelta(days=1)
        return _period(end - span, end)

    def as_args(self) -> dict[str, str]:
        return {"start": self.start.date().isoformat(), "end": self.end.date().isoformat()}


def today() -> date:
    return datetime.now(timezone.utc).date()


def _period(start: date, end: date) -> Period:
    s = datetime(start.year, start.month, start.day, tzinfo=timezone.utc)
    e = datetime(end.year, end.month, end.day, 23, 59, 59, tzinfo=timezone.utc)
    return Period(s, e, f"{start.isoformat()} to {end.isoformat()} (UTC)")


def _day(value: str, name: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        raise Refused(f"{name} must be a day as YYYY-MM-DD, not {value!r}.") from None


def period(start: Optional[str], end: Optional[str], days: Optional[int]) -> Optional[Period]:
    """The period a call asked for, or None when it gave none (ask then). Days are UTC, as on the screens."""
    if days is not None and (start or end):
        raise Refused("Give either days or start/end, not both.")
    if days is not None:
        if days < 0 or days > MAX_DAYS:
            raise Refused(f"days must be 0 to {MAX_DAYS}.")
        # The screens' "Last N days": from N days ago to today.
        return _period(today() - timedelta(days=days), today())
    if not start and not end:
        return None
    s = _day(start, "start") if start else None
    e = _day(end, "end") if end else today()
    if s is None:
        raise Refused("Give start too (or days).")
    if s > e:
        s, e = e, s
    if (e - s).days > MAX_DAYS:
        raise Refused(f"At most {MAX_DAYS} days at a time.")
    return _period(s, e)


def period_question() -> dict[str, Any]:
    t = today()
    first = t.replace(day=1)
    last_end = first - timedelta(days=1)
    last_start = last_end.replace(day=1)
    return {
        "id": "period",
        "header": "Period",
        "question": "Which period should I look at?",
        "options": [
            {"label": "Last 7 days", "description": f"{(t - timedelta(days=7)).isoformat()} to today (UTC), the Overview's default.", "set": {"days": 7}},
            {"label": "Last 30 days", "description": f"{(t - timedelta(days=30)).isoformat()} to today, the other screens' default.", "set": {"days": 30}},
            {"label": "This month", "description": f"{first.isoformat()} to today.", "set": {"start": first.isoformat(), "end": t.isoformat()}},
            {"label": "Last month", "description": f"{last_start.isoformat()} to {last_end.isoformat()}.", "set": {"start": last_start.isoformat(), "end": last_end.isoformat()}},
        ],
        "offer": "Skip this when the request already says or implies the period (this week, yesterday, since a launch).",
    }


def asking(questions: list[dict[str, Any]], note: str = "Nothing was read.") -> dict[str, Any]:
    return {
        "ask": questions,
        "note": f"{note} Put these to the user in one go (unless their request already answered them), then call again with the answers' set values.",
    }


def funnel_question(funnels: list[dict[str, Any]], *, new_option: bool = False) -> dict[str, Any]:
    options = [
        {"label": (f.get("label") or f["key"])[:60], "description": f"Key {f['key']}, {len(f.get('steps') or [])} steps.", "set": {"funnel": f["key"]}}
        for f in funnels
    ]
    shown = options[: 3 if new_option else 4]
    if new_option:
        shown.append({"label": "A new funnel", "description": "Give it a label and its steps.", "set": {"action": "add"}})
    question: dict[str, Any] = {"id": "funnel", "header": "Funnel", "question": "Which funnel?", "options": shown}
    rest = options[len(shown) - (1 if new_option else 0):]
    if rest:
        question["others"] = [o["set"]["funnel"] for o in rest]
    return question


def goal_question(goals: list[dict[str, Any]]) -> dict[str, Any]:
    """What a new funnel ends with: the pages where leads actually filled in forms, the busiest first."""
    options = [
        {"label": g["value"][:60], "description": f"A form submitted on this path: {g['count']} leads in the last 90 days.",
         "set": {"steps": [{"label": f"Visited {g['value']}", "type": "page", "path": g["value"]},
                           {"label": "Submitted form", "type": "event", "path": g["value"], "event_type": "form_submit"}]}}
        for g in goals[:3]
    ]
    options.append({"label": "Other steps", "description": "Pages or form submits they name, in order.", "set": {}})
    if len(options) < 2:
        options.insert(0, {"label": "A page visit", "description": "Steps that are page visits only.", "set": {}})
    return {
        "id": "steps",
        "header": "Steps",
        "question": "What should the funnel end with?",
        "options": options,
        "offer": "Each step is a page path (prefix match) or a form submit on a path; people must hit them in order.",
    }
