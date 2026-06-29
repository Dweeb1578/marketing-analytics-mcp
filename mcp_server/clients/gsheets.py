"""Google Sheets API client — reads Arnab's event tracker sheet."""

import logging
import re
from datetime import datetime

from dateutil import parser as _dateutil_parser
from google.oauth2 import service_account
from googleapiclient.discovery import build

from mcp_server import config
from mcp_server.cache import cached_breaker

logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
_SHEETS_TTL = 900  # 15 minutes

_service = None

# Column indices in the event calendar sheets
_COL_TYPE = 0
_COL_DATE = 1
_COL_NAME = 2
_COL_PLAYBOOK = 3
_COL_LOCATION = 4
_COL_BUDGET_SPENT = 5
_COL_BUDGET_TBD = 6
_COL_PAID_ALREADY = 8
_COL_ICP_REGS = 10
_COL_SAURABH = 11
_COL_PRIYAM = 12
_COL_APURV = 13
_COL_BRANDYN = 14
_COL_OTHERS = 16

_SHEET_NAMES = {
    "2026": "2026 Event Calendar",
    "2025": "2025 Event Calendar",
    "budget_2026": "2026 Budget Allocation",
}


def _get_service():
    global _service
    if _service is None:
        credentials = service_account.Credentials.from_service_account_file(
            config.SERVICE_ACCOUNT_PATH, scopes=_SCOPES
        )
        _service = build("sheets", "v4", credentials=credentials)
    return _service


def _parse_date(raw) -> dict:
    """Parse a raw date cell into start_date, end_date (YYYY-MM-DD strings)."""
    if raw is None or str(raw).strip() == "":
        return {"start_date": None, "end_date": None, "date_raw": "", "date_parsed": False}

    raw_str = str(raw).strip()
    result = {"date_raw": raw_str, "date_parsed": False, "start_date": None, "end_date": None}

    # Handle quarter/vague strings early
    if re.match(r"^Q[1-4]$", raw_str, re.IGNORECASE):
        return result

    # Handle multi-day ranges: "Jun 8–11" or "Jun 8-11" or "May 27 to 29"
    range_match = re.match(
        r"([A-Za-z]+ \d+)\s*[–\-]\s*(\d+)", raw_str
    ) or re.match(
        r"([A-Za-z]+ \d+)\s+to\s+(\d+)", raw_str, re.IGNORECASE
    )
    if range_match:
        try:
            start_str = range_match.group(1)
            end_day = range_match.group(2)
            # Default year for freeform dates like "Jun 8–11". Update when adding 2027 calendar.
            start_dt = _dateutil_parser.parse(start_str, default=datetime(2026, 1, 1))
            end_dt = start_dt.replace(day=int(end_day))
            if end_dt < start_dt:
                # Cross-month range (e.g. "May 30-2") — fall through to date_parsed=False
                pass
            else:
                result["start_date"] = start_dt.strftime("%Y-%m-%d")
                result["end_date"] = end_dt.strftime("%Y-%m-%d")
                result["date_parsed"] = True
                return result
        except Exception:
            pass

    # Try ISO format (handles "2026-05-27 00:00:00" and "2026-05-27")
    try:
        dt = datetime.fromisoformat(raw_str.split(" ")[0])
        result["start_date"] = dt.strftime("%Y-%m-%d")
        result["end_date"] = dt.strftime("%Y-%m-%d")
        result["date_parsed"] = True
        return result
    except ValueError:
        pass

    # Fuzzy parse with dateutil (handles "May 20 , Wed", etc.)
    try:
        # Default year for freeform dates like "Jun 8–11". Update when adding 2027 calendar.
        dt = _dateutil_parser.parse(raw_str, default=datetime(2026, 1, 1))
        result["start_date"] = dt.strftime("%Y-%m-%d")
        result["end_date"] = dt.strftime("%Y-%m-%d")
        result["date_parsed"] = True
        return result
    except Exception:
        pass

    return result


def _parse_attendee(raw) -> bool | str:
    """Normalize an attendee cell to True, 'maybe', or False."""
    if raw is None:
        return False
    val = str(raw).strip().lower()
    if not val:
        return False
    if val == "maybe":
        return "maybe"
    # Any non-empty, non-maybe value means attending
    return True


def _safe_float(raw) -> float | None:
    """Parse a cell value to float, returning None on failure."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return float(str(raw).replace("$", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def _safe_int(raw) -> int | None:
    """Parse a cell value to int, returning None on failure."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(float(str(raw).strip()))
    except (ValueError, TypeError):
        return None


def _get_cell(row: list, index: int):
    """Safely get a cell value from a row, returning None if out of bounds."""
    return row[index] if index < len(row) else None


def _parse_row(row: list, hyperlinks: list | None = None) -> dict | None:
    """Parse a single sheet row into a normalized event dict. Returns None if not an event row."""
    name = _get_cell(row, _COL_NAME)
    if not name or str(name).strip() == "":
        return None

    date_info = _parse_date(_get_cell(row, _COL_DATE))

    others_raw = _get_cell(row, _COL_OTHERS)
    others_list = []
    if others_raw:
        others_list = [n.strip() for n in re.split(r"[,+&]", str(others_raw)) if n.strip()]

    paid_raw = _get_cell(row, _COL_PAID_ALREADY)
    paid = bool(paid_raw and str(paid_raw).strip().lower() in ("yes", "y", "true", "1"))

    event_url = None
    if hyperlinks and len(hyperlinks) > _COL_NAME:
        event_url = hyperlinks[_COL_NAME]

    return {
        "name": str(name).strip(),
        "type": str(_get_cell(row, _COL_TYPE) or "").strip(),
        "location": str(_get_cell(row, _COL_LOCATION) or "").strip(),
        "playbook": str(_get_cell(row, _COL_PLAYBOOK) or "").strip(),
        "event_url": event_url,
        "start_date": date_info["start_date"],
        "end_date": date_info["end_date"],
        "date_raw": date_info["date_raw"],
        "date_parsed": date_info["date_parsed"],
        "budget_spent_k": _safe_float(_get_cell(row, _COL_BUDGET_SPENT)),
        "budget_tbd_k": _safe_float(_get_cell(row, _COL_BUDGET_TBD)),
        "paid_already": paid,
        "icp_regs": _safe_int(_get_cell(row, _COL_ICP_REGS)),
        "attendees": {
            "saurabh": _parse_attendee(_get_cell(row, _COL_SAURABH)),
            "priyam": _parse_attendee(_get_cell(row, _COL_PRIYAM)),
            "apurv": _parse_attendee(_get_cell(row, _COL_APURV)),
            "brandyn": _parse_attendee(_get_cell(row, _COL_BRANDYN)),
            "others": others_list,
        },
    }


def _extract_cell_hyperlink(cell: dict) -> str | None:
    """Return the URL from a cell, covering both link styles used in Google Sheets.

    Cell-level link (right-click → Link whole cell): stored in cell["hyperlink"].
    Rich-text link (select text → Ctrl+K): stored in textFormatRuns[n].format.link.uri.
    """
    url = cell.get("hyperlink")
    if url:
        return url
    for run in cell.get("textFormatRuns", []):
        link_uri = run.get("format", {}).get("link", {}).get("uri")
        if link_uri:
            return link_uri
    return None


def _fetch_sheet_rows(spreadsheet_id: str, sheet_name: str) -> list[dict]:
    """Fetch and parse all event rows, extracting cell values and hyperlinks in one API call."""
    service = _get_service()
    result = (
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[sheet_name],
            includeGridData=True,
        )
        .execute()
    )
    row_data = (
        result.get("sheets", [{}])[0]
        .get("data", [{}])[0]
        .get("rowData", [])
    )
    events = []
    # Skip header row (row 0)
    for rd in row_data[1:]:
        cells = rd.get("values", [])
        values = [c.get("formattedValue", "") or "" for c in cells]
        hyperlinks = [_extract_cell_hyperlink(c) for c in cells]
        parsed = _parse_row(values, hyperlinks)
        if parsed is not None:
            events.append(parsed)
    return events


@cached_breaker("gsheets", "gsheets", ttl=_SHEETS_TTL)
def fetch_events(year: str = "2026") -> list[dict]:
    """Fetch all events for a given year from the tracker sheet."""
    _VALID_YEARS = {"2025", "2026"}
    if year not in _VALID_YEARS:
        raise ValueError(f"Unsupported year '{year}'. Valid values: 2025, 2026")
    sheet_name = _SHEET_NAMES[year]
    spreadsheet_id = config.EVENTS_SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("EVENTS_SPREADSHEET_ID is not configured")
    return _fetch_sheet_rows(spreadsheet_id, sheet_name)


@cached_breaker("gsheets", "gsheets", ttl=_SHEETS_TTL)
def fetch_budget_rows(year: str = "2026") -> list[dict]:
    """Fetch budget allocation summary rows for a year."""
    _VALID_BUDGET_YEARS = {"2026"}
    if year not in _VALID_BUDGET_YEARS:
        raise ValueError(f"No budget sheet available for year '{year}'. Valid values: 2026")
    sheet_name = _SHEET_NAMES[f"budget_{year}"]
    spreadsheet_id = config.EVENTS_SPREADSHEET_ID
    if not spreadsheet_id:
        raise ValueError("EVENTS_SPREADSHEET_ID is not configured")

    service = _get_service()
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=sheet_name)
        .execute()
    )
    raw_rows = result.get("values", [])
    if len(raw_rows) < 4:
        return []

    # Budget sheet structure: header around row 4, categories below
    # Columns: Category | % | Budget | Avg cost per event | Committed | Budget left | # | Names
    budget_rows = []
    for row in raw_rows[3:]:  # skip pipeline goal headers
        if not row or not row[0] or str(row[0]).strip() in ("", "Category"):
            continue
        budget_rows.append({
            "category": str(row[0]).strip(),
            "budget_allocation": _safe_float(row[2] if len(row) > 2 else None),
            "committed": _safe_float(row[4] if len(row) > 4 else None),
            "budget_left": _safe_float(row[5] if len(row) > 5 else None),
            "event_count": _safe_int(row[6] if len(row) > 6 else None),
        })
    return budget_rows
