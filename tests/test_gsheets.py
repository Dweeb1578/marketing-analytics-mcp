"""Tests for gsheets client parsing utilities."""
import pytest
from unittest.mock import patch, MagicMock


# We import the functions directly — they don't need API credentials
from mcp_server.clients.gsheets import _parse_date, _parse_attendee, _parse_row


class TestParseDate:
    def test_iso_datetime_string(self):
        result = _parse_date("2026-05-27 00:00:00")
        assert result == {"start_date": "2026-05-27", "end_date": "2026-05-27", "date_raw": "2026-05-27 00:00:00", "date_parsed": True}

    def test_iso_date_string(self):
        result = _parse_date("2026-05-27")
        assert result == {"start_date": "2026-05-27", "end_date": "2026-05-27", "date_raw": "2026-05-27", "date_parsed": True}

    def test_freeform_with_day_name(self):
        result = _parse_date("May 20 , Wed")
        assert result["start_date"] == "2026-05-20"
        assert result["date_parsed"] is True

    def test_multi_day_range_with_dash(self):
        # "Jun 8–11" — en-dash range, same month
        result = _parse_date("Jun 8–11")
        assert result["start_date"] == "2026-06-08"
        assert result["end_date"] == "2026-06-11"
        assert result["date_parsed"] is True

    def test_multi_day_range_with_hyphen(self):
        result = _parse_date("Jun 8-11")
        assert result["start_date"] == "2026-06-08"
        assert result["end_date"] == "2026-06-11"
        assert result["date_parsed"] is True

    def test_quarter_string(self):
        result = _parse_date("Q2")
        assert result["start_date"] is None
        assert result["end_date"] is None
        assert result["date_raw"] == "Q2"
        assert result["date_parsed"] is False

    def test_empty_string(self):
        result = _parse_date("")
        assert result["start_date"] is None
        assert result["date_parsed"] is False

    def test_none_value(self):
        result = _parse_date(None)
        assert result["start_date"] is None
        assert result["date_parsed"] is False


class TestParseAttendee:
    def test_lowercase_y(self):
        assert _parse_attendee("y") is True

    def test_uppercase_y(self):
        assert _parse_attendee("Y") is True

    def test_yes(self):
        assert _parse_attendee("Yes") is True

    def test_confirmed_name(self):
        assert _parse_attendee("Saurabh") is True

    def test_maybe(self):
        assert _parse_attendee("Maybe") == "maybe"

    def test_lowercase_maybe(self):
        assert _parse_attendee("maybe") == "maybe"

    def test_blank(self):
        assert _parse_attendee("") is False

    def test_none(self):
        assert _parse_attendee(None) is False


class TestParseRow:
    def test_skips_row_with_no_event_name(self):
        row = ["Q1", "", "", "", "", "54.1", "", "54.1"] + [""] * 20
        assert _parse_row(row) is None

    def test_parses_conference_row(self):
        row = [
            "Conferences",              # A: type
            "2026-05-07 00:00:00",      # B: date
            "Controller Summit",         # C: name
            "Confirmed",                 # D: playbook
            "New York",                  # E: location
            "12.0",                      # F: budget_spent_k
            "",                          # G: budget_tbd_k
            "",                          # H: (unused)
            "Yes",                       # I: paid_already
            "",                          # J: (unused)
            "50",                        # K: icp_regs
            "y",                         # L: saurabh
            "Maybe",                     # M: priyam
            "Maybe",                     # N: apurv
            "",                          # O: brandyn
            "",                          # P: (unused)
            "Pratap, Arnab",             # Q: others
        ]
        result = _parse_row(row)
        assert result is not None
        assert result["name"] == "Controller Summit"
        assert result["type"] == "Conferences"
        assert result["location"] == "New York"
        assert result["start_date"] == "2026-05-07"
        assert result["budget_spent_k"] == 12.0
        assert result["paid_already"] is True
        assert result["icp_regs"] == 50
        assert result["attendees"]["saurabh"] is True
        assert result["attendees"]["priyam"] == "maybe"
        assert result["attendees"]["apurv"] == "maybe"
        assert result["attendees"]["brandyn"] is False
        assert result["attendees"]["others"] == ["Pratap", "Arnab"]

    def test_handles_short_row(self):
        # Rows can have fewer columns if trailing cells are empty
        row = ["Dinner", "2026-05-14 00:00:00", "SF Dinner with Jeff", "Confirmed", "San Francisco"]
        result = _parse_row(row)
        assert result is not None
        assert result["name"] == "SF Dinner with Jeff"
        assert result["attendees"]["saurabh"] is False


class TestFetchEvents:
    """Tests for fetch_events and fetch_budget_rows — mocks the Sheets API."""

    def _make_mock_service(self, rows: list[list]):
        """Build a mock Sheets API service returning the given rows."""
        mock_service = MagicMock()
        grid = [{"values": [{"formattedValue": cell} for cell in row]} for row in rows]
        mock_service.spreadsheets.return_value.get.return_value.execute.return_value = {
            "sheets": [{"data": [{"rowData": grid}]}]
        }
        return mock_service

    def test_fetch_events_filters_summary_rows(self):
        rows = [
            ["Type", "Dates", "Event", "Playbook", "Location", "Budget Spent $K"],
            ["Q1", "", "", "", "", "54.1"],  # summary row — no event name
            ["Conferences", "2026-05-07 00:00:00", "Controller Summit", "Confirmed", "New York", "12.0"],
        ]
        with patch("mcp_server.clients.gsheets._get_service") as mock_get, \
             patch("mcp_server.clients.gsheets.config") as mock_config:
            mock_get.return_value = self._make_mock_service(rows)
            mock_config.EVENTS_SPREADSHEET_ID = "fake-spreadsheet-id"
            mock_config.SERVICE_ACCOUNT_PATH = "fake-path"
            from mcp_server.clients import gsheets
            # Call the public function directly (bypasses cache via fresh mock)
            result = gsheets.fetch_events.__wrapped__("2026")
        assert len(result) == 1
        assert result[0]["name"] == "Controller Summit"

    def test_fetch_events_2025_resolves_correct_sheet(self):
        rows = [
            ["Type", "Dates", "Event"],
            ["Podcast", "2025-05-16 00:00:00", "Wassia Podcast"],
        ]
        with patch("mcp_server.clients.gsheets._get_service") as mock_get, \
             patch("mcp_server.clients.gsheets.config") as mock_config:
            mock_get.return_value = self._make_mock_service(rows)
            mock_config.EVENTS_SPREADSHEET_ID = "fake-spreadsheet-id"
            mock_config.SERVICE_ACCOUNT_PATH = "fake-path"
            from mcp_server.clients import gsheets
            result = gsheets.fetch_events.__wrapped__("2025")
            mock_get.return_value.spreadsheets().get.assert_called_once_with(
                spreadsheetId="fake-spreadsheet-id",
                ranges=["2025 Event Calendar"],
                includeGridData=True,
            )
        assert result[0]["name"] == "Wassia Podcast"

    def test_fetch_events_raises_if_spreadsheet_id_missing(self):
        with patch("mcp_server.clients.gsheets.config") as mock_config:
            mock_config.EVENTS_SPREADSHEET_ID = ""
            from mcp_server.clients import gsheets
            with pytest.raises(ValueError, match="EVENTS_SPREADSHEET_ID"):
                gsheets.fetch_events.__wrapped__("2026")
