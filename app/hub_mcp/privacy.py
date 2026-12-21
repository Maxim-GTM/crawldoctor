"""People's details in Claude's answers: masked in lists, whole on one record.

A list (leads, people, journeys, funnel people, AI-referred leads, live events) shows a name as its
initials and an email as its first letter and domain, and leaves out what people typed into forms. Opening
one person (get_visitor) shows everything, as the dashboard does, to members who have access to it.
"""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

# Fields that carry what someone typed, dropped from every list row.
TYPED = ("captured_data", "form_values", "form_data_shared", "values", "url_params")
# Addresses whose query string can carry it too (?email=…): lists keep them without it.
URLS = ("page_url", "captured_page", "referrer", "entry_page", "exit_page", "landing_page", "entry_referrer")


def without_query(url: Any) -> Any:
    if not isinstance(url, str):
        return url
    return url.split("?", 1)[0].split("#", 1)[0]


def mask_email(email: Optional[str]) -> Optional[str]:
    if not email or not isinstance(email, str):
        return email
    local, at, domain = email.strip().partition("@")
    if not at:
        return mask_name(email)
    return f"{local[:1]}***@{domain}" if local else f"***@{domain}"


def mask_name(name: Optional[str]) -> Optional[str]:
    if not name or not isinstance(name, str):
        return name
    if "@" in name:
        return mask_email(name)
    parts = [p for p in name.replace(".", " ").split() if p]
    return " ".join(f"{p[0].upper()}." for p in parts[:3]) or None


def form_fields(data: Any) -> Optional[list[str]]:
    """The names of a form's fields, without what was typed into them."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    if isinstance(data, dict):
        values = data.get("form_values") if isinstance(data.get("form_values"), dict) else data
        return sorted(str(k) for k in values)[:30]
    return None


def mask_row(row: dict[str, Any]) -> dict[str, Any]:
    """One list row with its person masked and anything typed left out."""
    out = dict(row)
    for key in ("email", "lead_email"):
        if key in out:
            out[key] = mask_email(out[key])
    for key in ("name", "lead_name", "full_name"):
        if key in out:
            out[key] = mask_name(out[key])
    for key in TYPED:
        out.pop(key, None)
    for key in URLS:
        if key in out:
            out[key] = without_query(out[key])
    if "event_data" in out:
        data = out.pop("event_data")
        if out.get("event_type") in ("form_submit", "form_input"):
            fields = form_fields(data)
            if fields:
                out["form_fields"] = fields
        elif isinstance(data, dict):
            # Clicks and scrolls: what was clicked, never field values.
            kept = {k: v for k, v in data.items() if k in ("element_text", "href", "tag", "depth", "percent", "target_url") and v not in (None, "")}
            if kept:
                out["event"] = {k: (v[:120] if isinstance(v, str) else v) for k, v in kept.items()}
    return out


def mask_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [mask_row(r) for r in rows]
