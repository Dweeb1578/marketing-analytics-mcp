"""Events Store House MCP tools — query Arnab's event tracker from Claude."""

import html as _html
import re as _re
from datetime import date, datetime, timedelta

from mcp_server.tools._shared import err, ok


# ── Pure logic functions (testable without MCP) ──────────────────


def _parse_filter_date(s: str) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _attendee_matches(val) -> bool:
    """Return True if an attendee is attending or maybe attending."""
    return val is True or val == "maybe"


def _events_upcoming_impl(
    events: list[dict],
    start_date: str = "",
    end_date: str = "",
) -> dict:
    today = date.today()
    start = _parse_filter_date(start_date) or today
    end = _parse_filter_date(end_date) or (today + timedelta(days=30))

    filtered = []
    for e in events:
        if not e.get("date_parsed") or not e.get("start_date"):
            continue
        try:
            event_start = date.fromisoformat(e["start_date"])
        except ValueError:
            continue
        if start <= event_start <= end:
            filtered.append(e)

    filtered.sort(key=lambda x: x.get("start_date", ""))
    return {"period": f"{start} to {end}", "count": len(filtered), "events": filtered}


def _events_search_impl(
    events: list[dict],
    query: str = "",
    event_type: str = "",
    location: str = "",
    attendee: str = "",
) -> dict:
    results = []
    q = query.lower()
    t = event_type.lower()
    loc = location.lower()
    a = attendee.lower()

    for e in events:
        if q and q not in e.get("name", "").lower() and q not in e.get("type", "").lower():
            continue
        if t and t not in e.get("type", "").lower():
            continue
        if loc and loc not in e.get("location", "").lower():
            continue
        if a:
            attendees = e.get("attendees", {})
            # Check named attendees
            matched = any(
                a in person.lower() and _attendee_matches(val)
                for person, val in attendees.items()
                if person != "others"
            )
            # Check others list
            if not matched:
                matched = any(a in name.lower() for name in attendees.get("others", []))
            if not matched:
                continue
        results.append(e)

    return {"count": len(results), "events": results}


def _events_detail_impl(events: list[dict], event_name: str) -> dict:
    needle = event_name.lower()
    for e in events:
        if needle in e.get("name", "").lower():
            return {"event": e}
    return {"event": None, "message": f"Event not found matching '{event_name}'"}


def _events_budget_impl(
    events: list[dict],
    budget_rows: list[dict],
    quarter: str = "",
    event_type: str = "",
) -> dict:
    t = event_type.lower()

    filtered = events
    if t:
        filtered = [e for e in events if t in e.get("type", "").lower()]

    # Quarter filter: Q1=Jan-Mar, Q2=Apr-Jun, Q3=Jul-Sep, Q4=Oct-Dec
    quarter_months = {"q1": [1, 2, 3], "q2": [4, 5, 6], "q3": [7, 8, 9], "q4": [10, 11, 12]}
    if quarter and quarter.lower() in quarter_months:
        months = quarter_months[quarter.lower()]
        def in_quarter(e):
            if not e.get("date_parsed") or not e.get("start_date"):
                return False
            try:
                m = date.fromisoformat(e["start_date"]).month
                return m in months
            except ValueError:
                return False
        filtered = [e for e in filtered if in_quarter(e)]

    total_spent = sum(e.get("budget_spent_k") or 0 for e in filtered)
    total_tbd = sum(e.get("budget_tbd_k") or 0 for e in filtered)

    # Group by type
    by_type: dict[str, float] = {}
    for e in filtered:
        etype = e.get("type", "Unknown")
        by_type[etype] = by_type.get(etype, 0) + (e.get("budget_spent_k") or 0)

    return {
        "filters": {"event_type": event_type or "all", "quarter": quarter or "all"},
        "event_count": len(filtered),
        "total_spent_k": round(total_spent, 2),
        "total_tbd_k": round(total_tbd, 2),
        "by_type": [
            {"type": k, "total_k": round(v, 2)}
            for k, v in sorted(by_type.items(), key=lambda x: -x[1])
        ],
        "budget_allocation": budget_rows,
    }


def _events_attendee_impl(
    events: list[dict],
    person: str,
    start_date: str = "",
    end_date: str = "",
) -> dict:
    p = person.lower()
    today = date.today()
    start = _parse_filter_date(start_date) or today
    end_d = _parse_filter_date(end_date)

    matched = []
    for e in events:
        attendees = e.get("attendees", {})
        attending = False
        # Check named attendee columns
        for name, val in attendees.items():
            if name != "others" and p in name.lower() and _attendee_matches(val):
                attending = True
                break
        # Check others list
        if not attending:
            attending = any(p in n.lower() for n in attendees.get("others", []))
        if not attending:
            continue

        # Apply date filter (always use start date, default to today)
        if e.get("date_parsed") and e.get("start_date"):
            try:
                event_start = date.fromisoformat(e["start_date"])
                if event_start < start:
                    continue
                if end_d and event_start > end_d:
                    continue
            except ValueError:
                pass

        matched.append(e)

    matched.sort(key=lambda x: (x.get("start_date") or "9999", x.get("name", "")))
    return {"person": person, "count": len(matched), "events": matched}


def _strip_html(content: str) -> str:
    """Strip HTML tags and collapse whitespace, preserving readable text."""
    content = _re.sub(r"<(script|style)[^>]*>.*?</\1>", "", content, flags=_re.DOTALL | _re.IGNORECASE)
    content = _re.sub(r"<[^>]+>", " ", content)
    content = _html.unescape(content)
    return _re.sub(r"\s+", " ", content).strip()


def _events_fetch_page_impl(events: list[dict], event_name: str) -> dict:
    import requests

    needle = event_name.lower()
    matches = [e for e in events if needle in e.get("name", "").lower()]
    if not matches:
        return {"error": f"No event found matching '{event_name}'"}
    event = matches[0]
    url = event.get("event_url")
    if not url:
        return {"event": event["name"], "url": None, "error": "No linked page for this event"}

    resp = requests.get(
        url,
        timeout=15,
        headers={"User-Agent": "Mozilla/5.0 (compatible; AcmeBot/1.0)"},
    )
    resp.raise_for_status()
    text = _strip_html(resp.text)
    return {"event": event["name"], "url": url, "content": text[:6000]}


# ── MCP Tool registration ────────────────────────────────────────


def register(mcp) -> None:
    @mcp.tool()
    def events_upcoming(
        start_date: str = "",
        end_date: str = "",
        year: str = "2026",
    ) -> str:
        """List upcoming Acme events in a date range.

        Args:
            start_date: Start date YYYY-MM-DD (default: today)
            end_date: End date YYYY-MM-DD (default: 30 days from today)
            year: Calendar year to query — "2025" or "2026" (default: "2026")
        """
        try:
            from mcp_server.clients import gsheets
            events = gsheets.fetch_events(year)
            return ok(_events_upcoming_impl(events, start_date, end_date))
        except Exception as ex:
            return err("events_upcoming", ex)

    @mcp.tool()
    def events_search(
        query: str = "",
        event_type: str = "",
        location: str = "",
        attendee: str = "",
        year: str = "2026",
    ) -> str:
        """Search Acme events by name, type, location, or attendee.

        Args:
            query: Text to search in event name or type (case-insensitive)
            event_type: Filter by type — e.g. "conference", "dinner", "webinar", "demo day"
            location: Filter by city or venue (case-insensitive)
            attendee: Filter by person attending — e.g. "saurabh", "apurv", "priyam"
            year: Calendar year — "2025" or "2026" (default: "2026")
        """
        try:
            from mcp_server.clients import gsheets
            events = gsheets.fetch_events(year)
            return ok(_events_search_impl(events, query, event_type, location, attendee))
        except Exception as ex:
            return err("events_search", ex)

    @mcp.tool()
    def events_detail(
        event_name: str,
        year: str = "2026",
    ) -> str:
        """Get full details for a specific event by name.

        Args:
            event_name: Full or partial event name to look up (case-insensitive)
            year: Calendar year — "2025" or "2026" (default: "2026")
        """
        try:
            from mcp_server.clients import gsheets
            events = gsheets.fetch_events(year)
            return ok(_events_detail_impl(events, event_name))
        except Exception as ex:
            return err("events_detail", ex)

    @mcp.tool()
    def events_budget_summary(
        year: str = "2026",
        quarter: str = "",
        event_type: str = "",
    ) -> str:
        """Get Acme events budget summary — total spend, breakdown by type and quarter.

        Args:
            year: Calendar year — "2025" or "2026" (default: "2026")
            quarter: Filter to a quarter — "Q1", "Q2", "Q3", or "Q4" (optional)
            event_type: Filter by event type — e.g. "conference", "dinner" (optional)
        """
        try:
            from mcp_server.clients import gsheets
            events = gsheets.fetch_events(year)
            budget_rows = gsheets.fetch_budget_rows(year)
            return ok(_events_budget_impl(events, budget_rows, quarter, event_type))
        except Exception as ex:
            return err("events_budget_summary", ex)

    @mcp.tool()
    def events_attendee_schedule(
        person: str,
        start_date: str = "",
        end_date: str = "",
        year: str = "2026",
    ) -> str:
        """Show all events a specific person is attending.

        Args:
            person: Person's first name — e.g. "saurabh", "apurv", "priyam", "brandyn", or "arnab"
            start_date: Only show events from this date onward YYYY-MM-DD (default: today)
            end_date: Only show events up to this date YYYY-MM-DD (optional)
            year: Calendar year — "2025" or "2026" (default: "2026")
        """
        try:
            from mcp_server.clients import gsheets
            events = gsheets.fetch_events(year)
            return ok(_events_attendee_impl(events, person, start_date, end_date))
        except Exception as ex:
            return err("events_attendee_schedule", ex)

    @mcp.tool()
    def events_fetch_page(
        event_name: str,
        year: str = "2026",
    ) -> str:
        """Fetch and read the linked event website for a specific event.

        Use this when you need details not in the sheet — venue, agenda, speakers,
        registration info, pricing. Fetches the URL linked in the event name cell.

        Args:
            event_name: Full or partial event name (case-insensitive)
            year: Calendar year — "2025" or "2026" (default: "2026")
        """
        try:
            from mcp_server.clients import gsheets
            events = gsheets.fetch_events(year)
            return ok(_events_fetch_page_impl(events, event_name))
        except Exception as ex:
            return err("events_fetch_page", ex)
