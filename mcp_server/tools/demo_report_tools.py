"""Demo-report persistence tools (Supabase-backed).

demo_report_save_week  — weekly skill's durability checkpoint (idempotent upsert).
demo_report_month_rollup — cheap monthly read + aggregate (no datapack, no reclassify).
"""

import json

from mcp_server.tools._shared import err, ok


def register(mcp) -> None:
    @mcp.tool()
    def demo_report_save_week(week_summary_json: str, leads_json: str) -> str:
        """Persist one week's classified demo report to Supabase (idempotent).

        Upserts the week-summary row on week_ending and replaces that week's lead
        rows. Re-running a week converges — never duplicates. Returns a non-fatal
        `warnings` list if pipeline_usd does not reconcile with counted-inbound
        lead amounts (the week is still saved).

        Args:
            week_summary_json: JSON object for one demo_report_weeks row. Required
                key: week_ending (YYYY-MM-DD, the Sunday). Other keys: week_start,
                total_inbound, unbranded, branded, direct, events, outbound_revivals,
                paid, flagged, ambiguous, ai_surface_leads, pipeline_usd, warnings,
                complete.
            leads_json: JSON array of per-lead rows. Each: deal_id, company, domain,
                classification, icp_fit, amount, dealstage, found_us,
                ai_surface_origin, hubspot_current_source, hubspot_update_to,
                rationale. week_ending is attached automatically.
        """
        try:
            from mcp_server.clients import demo_reports

            week_summary = json.loads(week_summary_json)
            leads = json.loads(leads_json) if leads_json else []
            saved = demo_reports.save_week(week_summary, leads)
            return ok({"saved": saved})
        except Exception as ex:
            return err("demo_report_save_week", ex)

    @mcp.tool()
    def demo_report_month_rollup(month: str) -> str:
        """Read all stored demo weeks for a month and return pre-aggregated totals.

        Pure Supabase read — no datapack pull, no HubSpot, no re-classification.
        The monthly skill renders the returned dict to a Google Doc tab.

        Args:
            month: Target month as YYYY-MM (e.g. "2026-05"). Returns weeks whose
                week_ending falls in that month, their leads, and summed totals.
                A month with no stored weeks returns an explicit note.
        """
        try:
            from mcp_server.clients import demo_reports

            return ok(demo_reports.get_month(month))
        except Exception as ex:
            return err("demo_report_month_rollup", ex)
