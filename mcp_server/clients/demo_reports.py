"""Supabase-backed demo-report persistence client.

Sole Supabase client in the server (recommendations registry removed). Stores
each weekly demo report's structured classifications so the monthly rollup is a
cheap read + render rather than a re-pull/re-classify of five datapacks.

Pure helpers (month_bounds, reconcile_pipeline, aggregate_month) are isolated and
unit-tested without a live DB; thin CRUD wrappers (save_week, get_month) sit on top.
"""

import logging
from datetime import date

from supabase import Client, create_client

from mcp_server import config

logger = logging.getLogger("mcp_server.demo_reports")

_client: Client | None = None

# Classification labels excluded from the counted-inbound pipeline figure.
# Matched as lowercase substrings of a lead's `classification`.
_EXCLUDED_KEYWORDS = (
    "outbound", "paid", "ambiguous", "flagged",
    "referral", "founder", "board of advisors",
)

_WEEK_SUM_FIELDS = (
    "total_inbound", "unbranded", "branded", "direct", "events",
    "outbound_revivals", "paid", "flagged", "ambiguous", "ai_surface_leads",
)


def get_client() -> Client:
    """Lazy-init Supabase client singleton. Raises if env vars not set."""
    global _client
    if _client is None:
        if not config.SUPABASE_URL or not config.SUPABASE_SERVICE_ROLE_KEY:
            raise RuntimeError(
                "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set"
            )
        _client = create_client(config.SUPABASE_URL, config.SUPABASE_SERVICE_ROLE_KEY)
    return _client


def month_bounds(month: str) -> tuple[date, date]:
    """Return [first_day, first_day_of_next_month) for a 'YYYY-MM' string."""
    year, mon = (int(x) for x in month.split("-"))
    start = date(year, mon, 1)
    end = date(year + 1, 1, 1) if mon == 12 else date(year, mon + 1, 1)
    return start, end


def _is_counted_inbound(classification: str) -> bool:
    c = (classification or "").lower()
    return not any(k in c for k in _EXCLUDED_KEYWORDS)


def reconcile_pipeline(week_summary: dict, leads: list[dict]) -> list[str]:
    """Warn if pipeline_usd != sum of counted-inbound lead amounts.

    Non-fatal: the caller still saves the week, surfacing the warning. A flagged
    week beats a lost week.
    """
    counted = sum(
        float(l.get("amount") or 0)
        for l in leads
        if _is_counted_inbound(l.get("classification", ""))
    )
    declared = float(week_summary.get("pipeline_usd") or 0)
    if round(counted, 2) != round(declared, 2):
        return [
            f"pipeline_usd mismatch: declared {declared} but counted-inbound "
            f"lead amounts sum to {round(counted, 2)}"
        ]
    return []


def aggregate_month(month: str, weeks: list[dict], leads: list[dict]) -> dict:
    """Pure aggregation of stored weeks + leads into monthly totals."""
    totals = {f: sum(int(w.get(f) or 0) for w in weeks) for f in _WEEK_SUM_FIELDS}
    totals["pipeline_usd"] = round(
        sum(float(w.get("pipeline_usd") or 0) for w in weeks), 2
    )
    return {
        "month": month,
        "week_count": len(weeks),
        "weeks": weeks,
        "leads": leads,
        "totals": totals,
        "note": "" if weeks else "no weeks stored for this month",
    }


# ── DB wrappers ─────────────────────────────────────────────────


def save_week(week_summary: dict, leads: list[dict]) -> dict:
    """Idempotently persist one week: upsert the week row, then replace its leads.

    Keyed on week_ending — re-running a week converges (never duplicates).
    """
    week_ending = week_summary["week_ending"]
    warnings = reconcile_pipeline(week_summary, leads)

    client = get_client()
    client.table("demo_report_weeks").upsert(
        week_summary, on_conflict="week_ending"
    ).execute()
    client.table("demo_report_leads").delete().eq(
        "week_ending", week_ending
    ).execute()
    if leads:
        rows = [{**l, "week_ending": week_ending} for l in leads]
        client.table("demo_report_leads").insert(rows).execute()

    return {
        "week_ending": week_ending,
        "leads_saved": len(leads),
        "warnings": warnings,
    }


def get_month(month: str) -> dict:
    """Read all stored weeks (+ their leads) whose week_ending falls in `month`
    (YYYY-MM), then return pre-aggregated monthly totals."""
    start, end = month_bounds(month)
    client = get_client()

    weeks = (
        client.table("demo_report_weeks")
        .select("*")
        .gte("week_ending", start.isoformat())
        .lt("week_ending", end.isoformat())
        .order("week_ending")
        .execute()
        .data
    )

    leads: list[dict] = []
    week_endings = [w["week_ending"] for w in weeks]
    if week_endings:
        leads = (
            client.table("demo_report_leads")
            .select("*")
            .in_("week_ending", week_endings)
            .order("week_ending")
            .execute()
            .data
        )

    return aggregate_month(month, weeks, leads)
