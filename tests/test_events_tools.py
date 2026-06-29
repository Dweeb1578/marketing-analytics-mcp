"""Tests for events MCP tools."""
import json
import pytest


# Sample event data matching what gsheets.fetch_events returns
SAMPLE_EVENTS = [
    {
        "name": "Controller Summit",
        "type": "Conferences",
        "location": "New York",
        "playbook": "Confirmed",
        "start_date": "2026-05-07",
        "end_date": "2026-05-07",
        "date_raw": "2026-05-07 00:00:00",
        "date_parsed": True,
        "budget_spent_k": 12.0,
        "budget_tbd_k": None,
        "paid_already": False,
        "icp_regs": 50,
        "attendees": {
            "saurabh": True,
            "priyam": "maybe",
            "apurv": "maybe",
            "brandyn": False,
            "others": [],
        },
    },
    {
        "name": "Gartner Finance Symposium",
        "type": "Conference",
        "location": "National Harbor MD",
        "playbook": "",
        "start_date": "2026-05-27",
        "end_date": "2026-05-27",
        "date_raw": "2026-05-27 00:00:00",
        "date_parsed": True,
        "budget_spent_k": 5.0,
        "budget_tbd_k": None,
        "paid_already": False,
        "icp_regs": None,
        "attendees": {
            "saurabh": True,
            "priyam": False,
            "apurv": False,
            "brandyn": False,
            "others": [],
        },
    },
    {
        "name": "SF Dinner with Jeff",
        "type": "Dinner",
        "location": "San Francisco",
        "playbook": "Confirmed",
        "start_date": "2026-05-14",
        "end_date": "2026-05-14",
        "date_raw": "2026-05-14 00:00:00",
        "date_parsed": True,
        "budget_spent_k": 1.0,
        "budget_tbd_k": None,
        "paid_already": False,
        "icp_regs": None,
        "attendees": {
            "saurabh": False,
            "priyam": False,
            "apurv": True,
            "brandyn": False,
            "others": [],
        },
    },
    {
        "name": "Nicolas Webinar",
        "type": "Webinar",
        "location": "Online",
        "playbook": "",
        "start_date": None,  # date not parsed (was "Q2")
        "end_date": None,
        "date_raw": "Q2",
        "date_parsed": False,
        "budget_spent_k": 15.0,
        "budget_tbd_k": None,
        "paid_already": False,
        "icp_regs": None,
        "attendees": {
            "saurabh": False,
            "priyam": True,
            "apurv": False,
            "brandyn": False,
            "others": [],
        },
    },
]


class TestEventsUpcoming:
    def test_returns_events_in_range(self):
        from mcp_server.tools.events_tools import _events_upcoming_impl
        result = _events_upcoming_impl(SAMPLE_EVENTS, start_date="2026-05-01", end_date="2026-05-20")
        names = [e["name"] for e in result["events"]]
        assert "Controller Summit" in names
        assert "SF Dinner with Jeff" in names
        # Gartner is May 27 — outside range
        assert "Gartner Finance Symposium" not in names

    def test_events_sorted_by_date(self):
        from mcp_server.tools.events_tools import _events_upcoming_impl
        result = _events_upcoming_impl(SAMPLE_EVENTS, start_date="2026-05-01", end_date="2026-05-31")
        dates = [e["start_date"] for e in result["events"] if e.get("start_date")]
        assert dates == sorted(dates)

    def test_excludes_unparsed_dates(self):
        from mcp_server.tools.events_tools import _events_upcoming_impl
        result = _events_upcoming_impl(SAMPLE_EVENTS, start_date="2026-05-01", end_date="2026-12-31")
        names = [e["name"] for e in result["events"]]
        # Nicolas Webinar has date_raw="Q2" and date_parsed=False — excluded from date-range queries
        assert "Nicolas Webinar" not in names


class TestEventsSearch:
    def test_search_by_type(self):
        from mcp_server.tools.events_tools import _events_search_impl
        result = _events_search_impl(SAMPLE_EVENTS, event_type="dinner")
        assert len(result["events"]) == 1
        assert result["events"][0]["name"] == "SF Dinner with Jeff"

    def test_search_by_location(self):
        from mcp_server.tools.events_tools import _events_search_impl
        result = _events_search_impl(SAMPLE_EVENTS, location="new york")
        assert len(result["events"]) == 1
        assert result["events"][0]["name"] == "Controller Summit"

    def test_search_by_query(self):
        from mcp_server.tools.events_tools import _events_search_impl
        result = _events_search_impl(SAMPLE_EVENTS, query="gartner")
        assert len(result["events"]) == 1
        assert result["events"][0]["name"] == "Gartner Finance Symposium"

    def test_search_by_attendee(self):
        from mcp_server.tools.events_tools import _events_search_impl
        result = _events_search_impl(SAMPLE_EVENTS, attendee="apurv")
        # apurv=True for SF Dinner, apurv="maybe" for Controller Summit
        names = [e["name"] for e in result["events"]]
        assert "SF Dinner with Jeff" in names
        assert "Controller Summit" in names

    def test_no_filters_returns_all(self):
        from mcp_server.tools.events_tools import _events_search_impl
        result = _events_search_impl(SAMPLE_EVENTS)
        assert len(result["events"]) == len(SAMPLE_EVENTS)


class TestEventsDetail:
    def test_exact_name_match(self):
        from mcp_server.tools.events_tools import _events_detail_impl
        result = _events_detail_impl(SAMPLE_EVENTS, "Controller Summit")
        assert result["event"]["name"] == "Controller Summit"
        assert result["event"]["budget_spent_k"] == 12.0

    def test_partial_name_match(self):
        from mcp_server.tools.events_tools import _events_detail_impl
        result = _events_detail_impl(SAMPLE_EVENTS, "gartner")
        assert result["event"]["name"] == "Gartner Finance Symposium"

    def test_not_found(self):
        from mcp_server.tools.events_tools import _events_detail_impl
        result = _events_detail_impl(SAMPLE_EVENTS, "SaaStr 2026")
        assert result.get("event") is None
        assert "not found" in result.get("message", "").lower()


class TestEventsBudgetSummary:
    def test_total_spend(self):
        from mcp_server.tools.events_tools import _events_budget_impl
        result = _events_budget_impl(SAMPLE_EVENTS, [])
        assert result["total_spent_k"] == pytest.approx(33.0)  # 12 + 5 + 1 + 15

    def test_breakdown_by_type(self):
        from mcp_server.tools.events_tools import _events_budget_impl
        result = _events_budget_impl(SAMPLE_EVENTS, [])
        by_type = {r["type"]: r["total_k"] for r in result["by_type"]}
        assert by_type["Webinar"] == pytest.approx(15.0)
        assert by_type["Dinner"] == pytest.approx(1.0)

    def test_filter_by_type(self):
        from mcp_server.tools.events_tools import _events_budget_impl
        result = _events_budget_impl(SAMPLE_EVENTS, [], event_type="conference")
        assert result["total_spent_k"] == pytest.approx(17.0)  # 12 + 5


class TestEventsAttendeeSchedule:
    def test_saurabh_events(self):
        from mcp_server.tools.events_tools import _events_attendee_impl
        # Call with start_date to ensure deterministic test (exclude past events)
        result = _events_attendee_impl(SAMPLE_EVENTS, "saurabh", start_date="2026-05-25")
        names = [e["name"] for e in result["events"]]
        assert "Gartner Finance Symposium" in names  # May 27 — future
        assert "SF Dinner with Jeff" not in names
        # Controller Summit is May 7 — in the past, excluded
        assert "Controller Summit" not in names

    def test_priyam_includes_maybe(self):
        from mcp_server.tools.events_tools import _events_attendee_impl
        # Pass start_date before Controller Summit (May 7) to include it
        result = _events_attendee_impl(SAMPLE_EVENTS, "priyam", start_date="2026-05-01")
        names = [e["name"] for e in result["events"]]
        # priyam=True for Nicolas Webinar, priyam="maybe" for Controller Summit
        assert "Nicolas Webinar" in names
        assert "Controller Summit" in names

    def test_filter_by_quarter(self):
        from mcp_server.tools.events_tools import _events_budget_impl
        # Q2 is Apr-Jun. Controller Summit (May 7), SF Dinner (May 14), and Gartner (May 27) are in Q2
        # Nicolas Webinar has no date — excluded from quarter filter
        result = _events_budget_impl(SAMPLE_EVENTS, [], quarter="Q2")
        # All dated events in May are Q2
        assert result["event_count"] == 3
        assert result["total_spent_k"] == pytest.approx(18.0)  # 12 + 5 + 1
