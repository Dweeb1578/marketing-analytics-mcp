"""Tests for the demo-report Supabase persistence client."""

import json
from datetime import date

from mcp_server.clients import demo_reports as dr
from mcp_server.tools import demo_report_tools


def test_month_bounds_mid_year():
    assert dr.month_bounds("2026-05") == (date(2026, 5, 1), date(2026, 6, 1))


def test_month_bounds_december_wraps_year():
    assert dr.month_bounds("2026-12") == (date(2026, 12, 1), date(2027, 1, 1))


def test_reconcile_pipeline_matches_returns_no_warning():
    week = {"week_ending": "2026-05-31", "pipeline_usd": 100.0}
    leads = [
        {"classification": "Inbound - Organic Unbranded", "amount": 60},
        {"classification": "Inbound - Organic Branded", "amount": 40},
    ]
    assert dr.reconcile_pipeline(week, leads) == []


def test_reconcile_pipeline_excludes_outbound_paid_flagged_from_sum():
    week = {"week_ending": "2026-05-31", "pipeline_usd": 100.0}
    leads = [
        {"classification": "Inbound - Organic Unbranded", "amount": 100},
        {"classification": "Outbound Revival", "amount": 500},
        {"classification": "Paid", "amount": 500},
        {"classification": "Founder - Direct", "amount": 500},
    ]
    # Only the 100 inbound counts -> reconciles, no warning.
    assert dr.reconcile_pipeline(week, leads) == []


def test_reconcile_pipeline_mismatch_returns_warning():
    week = {"week_ending": "2026-05-31", "pipeline_usd": 999.0}
    leads = [{"classification": "Inbound - Organic Branded", "amount": 100}]
    warnings = dr.reconcile_pipeline(week, leads)
    assert len(warnings) == 1
    assert "mismatch" in warnings[0]


def test_aggregate_month_sums_week_counts_and_pipeline():
    weeks = [
        {"week_ending": "2026-05-10", "total_inbound": 2, "unbranded": 1,
         "branded": 1, "direct": 0, "events": 0, "outbound_revivals": 1,
         "paid": 0, "flagged": 0, "ambiguous": 0, "ai_surface_leads": 1,
         "pipeline_usd": 50.0},
        {"week_ending": "2026-05-31", "total_inbound": 3, "unbranded": 2,
         "branded": 1, "direct": 0, "events": 0, "outbound_revivals": 0,
         "paid": 1, "flagged": 0, "ambiguous": 0, "ai_surface_leads": 0,
         "pipeline_usd": 70.0},
    ]
    leads = [{"week_ending": "2026-05-10", "company": "Acme"}]
    out = dr.aggregate_month("2026-05", weeks, leads)
    assert out["month"] == "2026-05"
    assert out["week_count"] == 2
    assert out["totals"]["total_inbound"] == 5
    assert out["totals"]["unbranded"] == 3
    assert out["totals"]["pipeline_usd"] == 120.0
    assert out["totals"]["ai_surface_leads"] == 1
    assert out["leads"] == leads
    assert out["note"] == ""


def test_aggregate_month_empty_has_note():
    out = dr.aggregate_month("2026-05", [], [])
    assert out["week_count"] == 0
    assert out["note"] == "no weeks stored for this month"
    assert out["totals"]["total_inbound"] == 0


class _FakeQuery:
    """Records chained calls; returns canned data on execute()."""

    def __init__(self, store, table, op):
        self.store = store
        self.table = table
        self.op = op
        self.payload = None
        self._filters = []

    def upsert(self, payload, on_conflict=None):
        self.op = "upsert"
        self.payload = payload
        self.store["calls"].append(("upsert", self.table, payload, on_conflict))
        return self

    def insert(self, payload):
        self.op = "insert"
        self.payload = payload
        self.store["calls"].append(("insert", self.table, payload))
        return self

    def delete(self):
        self.op = "delete"
        self.store["calls"].append(("delete", self.table))
        return self

    def select(self, _cols):
        self.op = "select"
        return self

    def _record_filter(self, kind, col, val):
        # Record against the active op so tests can assert the SCOPE of a
        # destructive delete and the range bounds of a select.
        self.store["filters"].append((self.op, kind, col, val))

    def eq(self, col, val):
        self._record_filter("eq", col, val)
        return self

    def gte(self, col, val):
        self._record_filter("gte", col, val)
        return self

    def lt(self, col, val):
        self._record_filter("lt", col, val)
        return self

    def in_(self, col, vals):
        self._record_filter("in", col, vals)
        return self

    def order(self, _col):
        return self

    def execute(self):
        data = self.store["data"].get(self.table, []) if self.op == "select" else []
        return type("Resp", (), {"data": data})()


class _FakeClient:
    def __init__(self, store):
        self.store = store

    def table(self, name):
        return _FakeQuery(self.store, name, "")


def _install_fake(monkeypatch, data=None):
    store = {"calls": [], "filters": [], "data": data or {}}
    monkeypatch.setattr(dr, "get_client", lambda: _FakeClient(store))
    return store


def test_save_week_upserts_then_replaces_leads(monkeypatch):
    store = _install_fake(monkeypatch)
    week = {"week_ending": "2026-05-31", "pipeline_usd": 0.0}
    leads = [{"company": "Acme", "classification": "Inbound - Organic Branded",
              "amount": 0}]
    result = dr.save_week(week, leads)

    ops = [c[0] for c in store["calls"]]
    # Order matters: upsert week, delete old leads, insert new leads.
    assert ops == ["upsert", "delete", "insert"]
    # The delete MUST be scoped to this week — a missing .eq() would truncate
    # every week's leads. Assert the delete filter explicitly.
    assert ("delete", "eq", "week_ending", "2026-05-31") in store["filters"]
    # Inserted lead row carries the week_ending FK.
    insert_call = next(c for c in store["calls"] if c[0] == "insert")
    assert insert_call[2][0]["week_ending"] == "2026-05-31"
    assert result["week_ending"] == "2026-05-31"
    assert result["leads_saved"] == 1
    assert result["warnings"] == []


def test_save_week_with_no_leads_skips_insert(monkeypatch):
    store = _install_fake(monkeypatch)
    dr.save_week({"week_ending": "2026-05-31", "pipeline_usd": 0.0}, [])
    ops = [c[0] for c in store["calls"]]
    assert ops == ["upsert", "delete"]  # no insert when leads empty


def test_get_month_filters_by_week_ending_range(monkeypatch):
    data = {
        "demo_report_weeks": [
            {"week_ending": "2026-05-31", "total_inbound": 3, "pipeline_usd": 70.0}
        ],
        "demo_report_leads": [{"week_ending": "2026-05-31", "company": "Acme"}],
    }
    store = _install_fake(monkeypatch, data)
    out = dr.get_month("2026-05")
    assert out["week_count"] == 1
    assert out["totals"]["total_inbound"] == 3
    assert out["leads"][0]["company"] == "Acme"
    # The weeks query MUST bound week_ending to [first-of-month, first-of-next).
    assert ("select", "gte", "week_ending", "2026-05-01") in store["filters"]
    assert ("select", "lt", "week_ending", "2026-06-01") in store["filters"]


class _FakeMCP:
    """Captures @mcp.tool()-decorated functions by name."""

    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def _register_tools():
    mcp = _FakeMCP()
    demo_report_tools.register(mcp)
    return mcp.tools


def test_save_week_tool_parses_json_and_calls_client(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "mcp_server.clients.demo_reports.save_week",
        lambda ws, leads: captured.update(ws=ws, leads=leads)
        or {"week_ending": ws["week_ending"], "leads_saved": len(leads),
            "warnings": []},
    )
    tools = _register_tools()
    out = json.loads(
        tools["demo_report_save_week"](
            '{"week_ending": "2026-05-31", "pipeline_usd": 0}',
            '[{"company": "Acme"}]',
        )
    )
    assert out["saved"]["week_ending"] == "2026-05-31"
    assert captured["leads"][0]["company"] == "Acme"


def test_save_week_tool_returns_err_on_bad_json():
    tools = _register_tools()
    out = json.loads(tools["demo_report_save_week"]("not json", "[]"))
    assert out["isError"] is True
    assert out["tool"] == "demo_report_save_week"


def test_month_rollup_tool_returns_aggregate(monkeypatch):
    monkeypatch.setattr(
        "mcp_server.clients.demo_reports.get_month",
        lambda month: {"month": month, "week_count": 0, "weeks": [],
                       "leads": [], "totals": {}, "note": "no weeks stored for this month"},
    )
    tools = _register_tools()
    out = json.loads(tools["demo_report_month_rollup"]("2026-05"))
    assert out["month"] == "2026-05"
    assert out["note"] == "no weeks stored for this month"
