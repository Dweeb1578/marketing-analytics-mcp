"""Composite tools — combine multiple client calls into one LLM-friendly response."""

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time, timedelta, timezone

from mcp_server.tools._shared import (
    branded_filter,
    country_filter,
    err,
    looks_like_ai_surface,
    ok,
    parse_dates,
    period_compare,
    week_boundaries,
)

# AI-surface referrer domains — kept in sync with ga4_tools._LLM_SOURCES.
_AI_SURFACES = [
    "perplexity.ai", "chat.openai.com", "chatgpt.com", "claude.ai",
    "gemini.google.com", "copilot.microsoft.com", "you.com", "phind.com",
]
# Bare assistant names a human might type into a "how did you hear about us?"
# field, mapped to the canonical surface domain in _AI_SURFACES. Referrers carry
# domains; self-reports carry names — many LLM referrals land with a plain
# example.com referrer, so the name is the only signal we get.
_AI_SURFACE_NAMES = {
    "claude": "claude.ai",
    "chatgpt": "chatgpt.com",
    "openai": "chatgpt.com",
    "perplexity": "perplexity.ai",
    "gemini": "gemini.google.com",
    "bard": "gemini.google.com",
    "copilot": "copilot.microsoft.com",
    "phind": "phind.com",
}
# Generic dropdown buckets that mean "the real answer is in the paired free-text
# (Others) field" — never a useful discovery answer on their own.
_OTHERS_BUCKET = {"other", "others"}

# Rich property sets pulled per object so the datapack is self-contained.
_DEAL_PROPS = [
    "dealname", "amount", "dealstage", "pipeline", "createdate", "closedate",
    "primary_source", "demo_outcome_updated_date", "hubspot_owner_id", "description",
]
_COMPANY_PROPS = [
    "name", "domain", "industry", "numberofemployees", "annualrevenue",
    "country", "city", "description",
]
_CONTACT_PROPS = [
    "firstname", "lastname", "email", "jobtitle",
    "hs_analytics_source", "hs_analytics_source_data_1", "hs_analytics_source_data_2",
    "hs_analytics_first_url", "hs_analytics_first_referrer",
    "hs_analytics_last_url", "hs_analytics_last_referrer",
    "hs_latest_source", "hs_latest_source_data_1", "hs_latest_source_data_2",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
]
# Standing competitor pages always probed in the traffic datapack.
_ALTERNATIVES_PAGES = [
    "/alternatives/maxio", "/alternatives/chargebee",
    "/alternatives/recurly", "/alternatives/zuora",
]
# Per-deal enrichment is ~30+ sequential HubSpot calls; running deals through a
# bounded thread pool collapses ~10 deals' wall-time from ~90s (which blew past
# the MCP client timeout) to ~15s. Bounded so peak request rate stays within
# HubSpot's limit — and the session retries any 429, so data stays complete.
_ENRICH_WORKERS = 6
# Normalised (space-delimited, lowercase) substrings that mark a "How did you find us?"
# form field. HubSpot keys form values by the internal property name (e.g.
# "how_did_you_hear_about_us"), so names are normalised before matching — see _norm_field_name.
_DISCOVERY_FIELD_HINTS = (
    "where did you find", "where did you hear",
    "how did you find", "how did you hear",
    "hear about us", "find out about us",
)


def _to_epoch_ms(d: date, end_of_day: bool = False) -> int:
    """UTC epoch milliseconds for a date (midnight, or 23:59:59.999 if end_of_day)."""
    t = time(23, 59, 59, 999000) if end_of_day else time(0, 0)
    return int(datetime.combine(d, t, tzinfo=timezone.utc).timestamp() * 1000)


def _parse_hs_date(val) -> date | None:
    """Parse a HubSpot date/datetime property value (epoch-ms string or ISO) to a date."""
    if val in (None, ""):
        return None
    s = str(val)
    if s.isdigit():
        return datetime.fromtimestamp(int(s) / 1000, tz=timezone.utc).date()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _contact_signals(contact: dict, discovery: str = "") -> dict:
    """Pre-compute the mechanical attribution signals so the LLM only judges, not extracts.

    `discovery` is the self-reported 'how did you hear about us?' answer. A buyer
    who types "Claude"/"ChatGPT" there is the strongest AEO signal there is, yet
    arrives with a plain example.com referrer — so the name must feed ai_surface_origin.
    """
    first_ref = (contact.get("hs_analytics_first_referrer") or "").lower()
    last_ref = (contact.get("hs_analytics_last_referrer") or "").lower()
    utm_source = (contact.get("utm_source") or "").lower()
    disc = discovery.lower()
    ai_hit = (
        next((s for s in _AI_SURFACES if s in first_ref or s in last_ref), None)
        or next((canon for name, canon in _AI_SURFACE_NAMES.items() if name in disc), None)
        or ("llm" if utm_source == "llm" else None)
    )
    return {
        "source_data_1": contact.get("hs_analytics_source_data_1") or "",
        "source_data_2": contact.get("hs_analytics_source_data_2") or "",
        "first_referrer": contact.get("hs_analytics_first_referrer") or "",
        "last_referrer": contact.get("hs_analytics_last_referrer") or "",
        "utm_source": contact.get("utm_source") or "",
        "first_url": contact.get("hs_analytics_first_url") or "",
        "ai_surface_origin": ai_hit or "",
    }


def _norm_field_name(name: str) -> str:
    """Lowercase a form-field name and collapse separators (_ - . etc.) to single spaces.

    HubSpot returns form values keyed by the internal property name
    ("how_did_you_hear_about_us"), not the human label, so the raw key never
    contains spaces. Normalising lets the space-delimited hints match either form.
    """
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


def _discovery_answer(form_subs: list[dict]) -> str:
    """Extract the 'Where did you find us' answer from a contact's form submissions.

    HubSpot pairs a dropdown ("Where did you hear about Acme?") with a free-text
    overflow ("... (Others)") filled only when the dropdown is "Others". Both field
    names match the discovery hints, so returning the first match yields a useless
    "Others" and buries the real answer ("Claude"). Prefer any specific answer;
    fall back to the bucket only when nothing more specific was filled in.
    """
    bucket = ""
    for sub in form_subs:
        for name, value in (sub.get("field_values") or {}).items():
            if not value or not any(h in _norm_field_name(name) for h in _DISCOVERY_FIELD_HINTS):
                continue
            if str(value).strip().lower() in _OTHERS_BUCKET:
                bucket = bucket or str(value)
                continue
            return str(value)
    return bucket


def _enrich_deal(hubspot, deal: dict, max_contacts: int, warnings: list[str]) -> dict:
    """Assemble the full per-deal object. Per-fetch failures degrade to warnings."""
    deal_id = deal.get("id", "")
    entry: dict = {"deal": deal, "company": {}, "contacts": [],
                   "notes": [], "meetings": [], "timeline": {}}

    def _try(label, fn, default):
        try:
            return fn()
        except Exception as ex:  # noqa: BLE001 — degrade, don't abort the pack
            warnings.append(f"deal {deal_id}: {label} failed — {ex}")
            return default

    assoc = _try("associations", lambda: hubspot.get_deal_associations(deal_id),
                 {"contact_ids": [], "company_ids": []})
    entry["deal"] = _try("deal detail", lambda: hubspot.get_deal(deal_id, _DEAL_PROPS), deal)
    entry["timeline"] = _try(
        "activity timeline", lambda: hubspot.get_deal_activity_timeline(deal_id), {})

    company_id = next(iter(assoc.get("company_ids", [])), None)
    if company_id:
        entry["company"] = _try(
            "company", lambda: hubspot.get_company(company_id, _COMPANY_PROPS), {})
        entry["notes"] = _try(
            "company notes", lambda: hubspot.get_company_notes(company_id), [])
        entry["meetings"] = _try(
            "company meetings", lambda: hubspot.get_company_meetings(company_id), [])

    for contact_id in assoc.get("contact_ids", [])[:max_contacts]:
        contact = _try(
            f"contact {contact_id}",
            lambda cid=contact_id: hubspot.get_contact(cid, _CONTACT_PROPS), None)
        if contact is None:
            continue
        forms = _try(
            f"contact {contact_id} forms",
            lambda cid=contact_id: hubspot.get_contact_form_submissions(cid), [])
        discovery = _discovery_answer(forms)
        signals = _contact_signals(contact, discovery)
        # Surface the self-reported source inside `signals` too — it's the highest-value
        # attribution input, so it sits next to the rest the classifier reads.
        signals["form_discovery_answer"] = discovery
        entry["contacts"].append({
            "contact": contact,
            "journey": _try(
                f"contact {contact_id} journey",
                lambda cid=contact_id: hubspot.get_contact_page_visits(cid), []),
            "email_engagement": _try(
                f"contact {contact_id} email",
                lambda cid=contact_id: hubspot.get_contact_email_engagement(cid), []),
            "meetings": _try(
                f"contact {contact_id} meetings",
                lambda cid=contact_id: hubspot.get_contact_meetings(cid), []),
            "form_discovery_answer": discovery,
            "signals": signals,
        })
    return entry


def register(mcp) -> None:
    @mcp.tool()
    def gsc_quick_snapshot(
        start_date: str = "",
        end_date: str = "",
        country: str = "",
    ) -> str:
        """GSC totals + top 10 queries + top 10 pages in one call.

        Replaces calling gsc_totals, gsc_search_analytics(query), and
        gsc_search_analytics(page) separately. Use this as the starting
        point for any 'how is organic search doing?' question.

        Args:
            start_date: Start date YYYY-MM-DD (default: 31 days ago)
            end_date: End date YYYY-MM-DD (default: 3 days ago)
            country: 3-letter country code (e.g. usa, gbr). Empty for global.
        """
        try:
            from mcp_server.clients import gsc

            start, end = parse_dates(start_date, end_date, lag_days=3)

            country_filters = (
                [{"filters": [{"dimension": "country", "operator": "equals",
                                "expression": country.lower()}]}]
                if country else None
            )

            totals = gsc.fetch_totals(start, end)
            top_queries = gsc.fetch_search_analytics(
                start, end, dimensions=["query"], row_limit=10,
                dimension_filter_groups=country_filters,
            )
            top_pages = gsc.fetch_search_analytics(
                start, end, dimensions=["page"], row_limit=10,
                dimension_filter_groups=country_filters,
            )
            top_queries.sort(key=lambda r: r.get("clicks", 0), reverse=True)
            top_pages.sort(key=lambda r: r.get("clicks", 0), reverse=True)

            return ok({
                "period": f"{start} to {end}",
                "totals": totals,
                "top_queries": top_queries[:10],
                "top_pages": top_pages[:10],
            })
        except Exception as ex:
            return err("gsc_quick_snapshot", ex)

    @mcp.tool()
    def ga4_quick_snapshot(
        start_date: str = "",
        end_date: str = "",
    ) -> str:
        """GA4 site engagement + channel breakdown + top 10 pages in one call.

        Replaces calling ga4_site_engagement, ga4_channel_breakdown, and
        ga4_top_pages separately. Use this as the starting point for any
        'how is our website traffic doing?' question.

        Args:
            start_date: Start date YYYY-MM-DD (default: 28 days ago)
            end_date: End date YYYY-MM-DD (default: today)
        """
        try:
            from mcp_server.clients import ga4

            start, end = parse_dates(start_date, end_date)

            engagement = ga4.fetch_site_engagement(start, end)
            channels = ga4.fetch_channel_breakdown(start, end)
            top_pages = ga4.fetch_pages_by_dimension(
                start, end, extra_dim="pagePath",
                metrics=["sessions", "totalUsers", "engagementRate"],
                limit=10,
            )

            return ok({
                "period": f"{start} to {end}",
                "engagement": engagement,
                "channels": channels,
                "top_pages": top_pages,
            })
        except Exception as ex:
            return err("ga4_quick_snapshot", ex)

    @mcp.tool()
    def marketing_snapshot(
        start_date: str = "",
        end_date: str = "",
    ) -> str:
        """Full marketing overview: GSC organic + GA4 traffic in one call.

        Use this as the first tool for any weekly or ad-hoc 'give me an
        overview of marketing performance' question. Returns GSC totals,
        top queries, top pages, GA4 engagement, and channel breakdown.

        Args:
            start_date: Start date YYYY-MM-DD (default: 28 days ago)
            end_date: End date YYYY-MM-DD (default: today)
        """
        try:
            from mcp_server.clients import gsc, ga4

            start, end = parse_dates(start_date, end_date)
            gsc_start, gsc_end = parse_dates(start_date, end_date, lag_days=3)

            gsc_totals = gsc.fetch_totals(gsc_start, gsc_end)
            gsc_queries = gsc.fetch_search_analytics(
                gsc_start, gsc_end, dimensions=["query"], row_limit=10,
            )
            gsc_queries.sort(key=lambda r: r.get("clicks", 0), reverse=True)

            ga4_engagement = ga4.fetch_site_engagement(start, end)
            ga4_channels = ga4.fetch_channel_breakdown(start, end)

            return ok({
                "period": f"{start} to {end}",
                "gsc": {
                    "period": f"{gsc_start} to {gsc_end}",
                    "totals": gsc_totals,
                    "top_queries": gsc_queries[:10],
                },
                "ga4": {
                    "engagement": ga4_engagement,
                    "channels": ga4_channels,
                },
            })
        except Exception as ex:
            return err("marketing_snapshot", ex)

    @mcp.tool()
    def demo_report_datapack(
        week_ending: str = "",
        weeks_back: int = 1,
        max_contacts_per_deal: int = 3,
    ) -> str:
        """Complete, deterministic data pack for the weekly inbound demo report (READ-ONLY).

        Does in Python everything the demo skill used to hand-orchestrate: computes
        the Mon–Sun target week, runs the exhaustive "Inbound - Organic" unclassified
        sweep (paginated to the end), fetches in-period demo-outcome deals, and fully
        enriches every deal (associations, company, contacts, notes, meetings, activity
        timeline, form submissions) with pre-computed attribution `signals`. The LLM's
        only remaining job is classification judgment + narrative.

        Returns one JSON object: target/prev weeks, in_period_deals[], stale_unclassified[],
        converting_urls[], plus `complete` and `warnings` so partial pulls are explicit
        instead of silently improvised.

        Args:
            week_ending: Anchor date YYYY-MM-DD; the target week is the most recent
                completed Mon–Sun on/before it (default: today).
            weeks_back: Completed weeks back to target (default: 1 = last week).
            max_contacts_per_deal: Cap on contacts enriched per deal (default: 3).
        """
        try:
            from mcp_server.clients import hubspot

            t_start, t_end, p_start, p_end = week_boundaries(week_ending, weeks_back)
            warnings: list[str] = []
            today = date.today()

            # --- Step 2b: in-period unclassified deals (Organic + Direct) ---
            start_ms = str(_to_epoch_ms(t_start))
            end_ms = str(_to_epoch_ms(t_end, end_of_day=True))
            in_period_filter = [{"filters": [
                {"propertyName": "demo_outcome_updated_date", "operator": "BETWEEN",
                 "value": start_ms, "highValue": end_ms},
                {"propertyName": "primary_source", "operator": "IN",
                 "values": ["Inbound - Direct", "Inbound - Organic"]},
            ]}]
            period_deals = hubspot.search_deals(
                in_period_filter, _DEAL_PROPS, limit=100,
                sort_by="demo_outcome_updated_date",
            )["results"]
            in_period_ids = {d.get("id") for d in period_deals}

            # --- Step 1.5: exhaustive "Inbound - Organic" sweep (paginate to end) ---
            sweep: list[dict] = []
            cursor = ""
            while True:
                page = hubspot.search_deals(
                    [{"filters": [{"propertyName": "primary_source",
                                   "operator": "EQ", "value": "Inbound - Organic"}]}],
                    _DEAL_PROPS, limit=100, sort_by="createdate", after=cursor,
                )
                sweep.extend(page["results"])
                cursor = page.get("next_cursor") or ""
                if not cursor:
                    break

            one_year_ago = today - timedelta(days=365)
            stale: list[dict] = []
            for d in sweep:
                if d.get("id") in in_period_ids:
                    continue  # already a main deal
                outcome = _parse_hs_date(d.get("demo_outcome_updated_date"))
                if outcome is None or outcome < one_year_ago:
                    continue  # silently ignore stale > 1yr (skill rule)
                if not (t_start <= outcome <= t_end):
                    d["days_unclassified"] = (today - outcome).days
                    stale.append(d)

            # --- Enrich every deal we report on (in-period + out-of-period stale) ---
            # Concurrent across deals (order preserved) — see _ENRICH_WORKERS. Each
            # _enrich_deal still degrades its own per-fetch failures to warnings, so a
            # bad deal can't fail the pack. The shared `warnings` list is appended from
            # worker threads (atomic under the GIL) and sorted below for determinism.
            all_deals = period_deals + stale
            enriched: list[dict] = [None] * len(all_deals)
            with ThreadPoolExecutor(max_workers=_ENRICH_WORKERS) as pool:
                futures = {
                    pool.submit(_enrich_deal, hubspot, d, max_contacts_per_deal, warnings): i
                    for i, d in enumerate(all_deals)
                }
                for fut in as_completed(futures):
                    enriched[futures[fut]] = fut.result()

            in_period_enriched = enriched[:len(period_deals)]
            stale_enriched = enriched[len(period_deals):]
            for d, grp in zip(stale, stale_enriched):
                grp["days_unclassified"] = d.get("days_unclassified")

            converting_urls = sorted({
                c["signals"]["first_url"]
                for grp in (in_period_enriched + stale_enriched)
                for c in grp["contacts"]
                if c["signals"].get("first_url")
            })

            # Per-page GA4 engagement for each converting URL — a page-quality signal for
            # the per-lead block. A 28-day window ending at the target-week close gives a
            # stable read (engagement is page quality, not a weekly metric). Concurrent +
            # degrade-to-warnings, same pattern as the deal enrichment above.
            from mcp_server.clients import ga4
            eng_start = t_end - timedelta(days=27)
            ga4_engagement_by_url: dict = {}

            def _page_eng(url):
                try:
                    return url, ga4.fetch_page_engagement(eng_start, t_end, url)
                except Exception as ex:  # noqa: BLE001 — degrade, don't abort the pack
                    warnings.append(f"ga4 engagement for {url} failed — {ex}")
                    return url, {}

            if converting_urls:
                with ThreadPoolExecutor(max_workers=_ENRICH_WORKERS) as pool:
                    for url, eng in pool.map(_page_eng, converting_urls):
                        ga4_engagement_by_url[url] = eng

            warnings.sort()  # deterministic order despite concurrent appends
            return ok({
                "target_week": f"{t_start} to {t_end}",
                "prev_week": f"{p_start} to {p_end}",
                "in_period_deals": in_period_enriched,
                "stale_unclassified": stale_enriched,
                "converting_urls": converting_urls,
                "ga4_engagement_by_url": ga4_engagement_by_url,
                "ai_surfaces": _AI_SURFACES,
                "complete": not warnings,
                "warnings": warnings,
            })
        except Exception as ex:
            return err("demo_report_datapack", ex)

    @mcp.tool()
    def traffic_report_datapack(week_ending: str = "", weeks_back: int = 1) -> str:
        """Complete, deterministic data pack for the weekly traffic report (READ-ONLY).

        Folds the traffic skill's GSC / Bing / GA4 / Google Ads batches plus LLM-referral
        gathering into one Python call: computes the Mon–Sun target + previous weeks (GSC
        gets its ~3-day lag), pulls every metric, and pre-computes the cross-references the
        skill used to ask the LLM to derive — the "Bing leads Google" candidate list and any
        emerging AI-surface referrer not yet in the curated list.

        Each platform batch is isolated so one API failure degrades to a `warnings` entry
        instead of aborting the pack.

        Args:
            week_ending: Anchor date YYYY-MM-DD (default: today).
            weeks_back: Completed weeks back to target (default: 1 = last week).
        """
        try:
            from mcp_server.clients import bing, ga4, google_ads, gsc
            from google.analytics.data_v1beta.types import OrderBy

            t_start, t_end, p_start, p_end = week_boundaries(week_ending, weeks_back)
            # GSC lags ~3 days; if the target week is recent, cap its end at the lag horizon.
            gsc_horizon = date.today() - timedelta(days=3)
            g_end = min(t_end, gsc_horizon)
            warnings: list[str] = []
            usa = country_filter("usa")

            def _batch(label, fn, default):
                try:
                    return fn()
                except Exception as ex:  # noqa: BLE001
                    warnings.append(f"{label} failed — {ex}")
                    return default

            # ---- GSC ----
            def _gsc_totals(s, e):
                rows = gsc.fetch_search_analytics(
                    s, e, dimensions=[], dimension_filter_groups=usa, row_limit=1)
                cols = ("clicks", "impressions", "ctr", "position")
                return {k: (rows[0].get(k, 0) if rows else 0) for k in cols}

            def _gsc_branded(s, e):
                def first(rows):
                    cols = ("clicks", "impressions", "ctr", "position")
                    return {k: (rows[0].get(k, 0) if rows else 0) for k in cols}
                b = gsc.fetch_search_analytics(
                    s, e, dimensions=[],
                    dimension_filter_groups=branded_filter(["acme"], True) + (usa or []),
                    row_limit=1)
                u = gsc.fetch_search_analytics(
                    s, e, dimensions=[],
                    dimension_filter_groups=branded_filter(["acme"], False) + (usa or []),
                    row_limit=1)
                return {"branded": first(b), "unbranded": first(u)}

            gsc_block = {
                "period": f"{g_end - timedelta(days=6)} to {g_end}",
                "totals_current": _batch("gsc totals (cur)", lambda: _gsc_totals(t_start, g_end), {}),
                "totals_prev": _batch("gsc totals (prev)", lambda: _gsc_totals(p_start, p_end), {}),
                "branded_current": _batch("gsc branded (cur)", lambda: _gsc_branded(t_start, g_end), {}),
                "branded_prev": _batch("gsc branded (prev)", lambda: _gsc_branded(p_start, p_end), {}),
                "movers": _batch("gsc movers", lambda: period_compare(
                    lambda s, e: gsc.fetch_page_metrics(s, e, country="usa"),
                    p_start, p_end, t_start, g_end, key_field="page",
                    sort_by="position_change", limit=10000), []),
                "zero_click": _batch("gsc zero-click", lambda: sorted(
                    [r for r in gsc.fetch_page_metrics(t_start, g_end, country="usa")
                     if (r.get("impressions", 0) or 0) >= 100 and (r.get("clicks", 0) or 0) == 0],
                    key=lambda r: r.get("impressions", 0), reverse=True)[:100], []),
                "top_queries": _batch("gsc queries", lambda: gsc.fetch_search_analytics(
                    t_start, g_end, dimensions=["query"],
                    dimension_filter_groups=usa, row_limit=500), []),
                "alternatives_pages": {},
            }
            for pg in _ALTERNATIVES_PAGES:
                gsc_block["alternatives_pages"][pg] = _batch(
                    f"gsc page_query_matrix {pg}",
                    lambda pg=pg: gsc.fetch_search_analytics(
                        t_start, g_end, dimensions=["query"],
                        dimension_filter_groups=[{"filters": [
                            {"dimension": "page", "operator": "contains", "expression": pg}]}]
                        + (usa or []),
                        row_limit=100), [])

            # ---- Bing (hardcoded US in client) ----
            bing_block = {
                "top_queries": _batch("bing queries", lambda: bing.fetch_bing_top_queries(t_start, t_end), []),
                "top_pages": _batch("bing pages", lambda: bing.fetch_bing_top_pages(t_start, t_end), []),
                "compare_pages": _batch("bing compare pages", lambda: period_compare(
                    bing.fetch_bing_top_pages, p_start, p_end, t_start, t_end,
                    key_field="page", metrics=("clicks", "impressions"),
                    sort_by="clicks_change", limit=50), []),
                "compare_queries": _batch("bing compare queries", lambda: period_compare(
                    bing.fetch_bing_top_queries, p_start, p_end, t_start, t_end,
                    key_field="query", sort_by="clicks_change", limit=50), []),
            }

            # ---- GA4 ----
            def _ga4_report(metrics, dims, dim_filter, order_metric, limit=100):
                return ga4.run_report(
                    t_start, t_end, metrics=metrics, dimensions=dims,
                    dimension_filter=dim_filter,
                    order_by=[OrderBy(metric=OrderBy.MetricOrderBy(metric_name=order_metric), desc=True)],
                    limit=limit)

            us = "United States"
            referrers = _batch("ga4 referrers", lambda: _ga4_report(
                ["sessions", "totalUsers", "engagementRate", "keyEvents"],
                ["sessionSource", "sessionMedium"], ga4._build_filter(us), "sessions", 100), [])
            emerging = sorted({
                (r.get("sessionSource") or "").lower()
                for r in referrers
                if looks_like_ai_surface(r.get("sessionSource"))
                and (r.get("sessionSource") or "").lower() not in _AI_SURFACES
            })

            def _llm(s, e):
                combined = ga4._and_filters(
                    ga4._in_list_filter("sessionSource", _AI_SURFACES), ga4._build_filter(us))
                rows = ga4.run_report(
                    s, e, metrics=["sessions", "totalUsers", "engagementRate", "keyEvents"],
                    dimensions=["sessionSource"], dimension_filter=combined, limit=20)
                return {
                    "sources": rows,
                    "total_sessions": sum(r.get("sessions", 0) for r in rows),
                    "total_key_events": sum(r.get("keyEvents", 0) for r in rows),
                }

            ga4_block = {
                "channels_current": _batch("ga4 channels (cur)",
                    lambda: ga4.fetch_channel_breakdown(t_start, t_end, country=us), []),
                "channels_prev": _batch("ga4 channels (prev)",
                    lambda: ga4.fetch_channel_breakdown(p_start, p_end, country=us), []),
                "conversions_by_page": _batch("ga4 conversions", lambda: _ga4_report(
                    ["sessions", "totalUsers", "keyEvents", "engagementRate"],
                    ["landingPagePlusQueryString"], ga4._build_filter(us), "keyEvents", 50), []),
                "llm_current": _batch("ga4 llm (cur)", lambda: _llm(t_start, t_end), {}),
                "llm_prev": _batch("ga4 llm (prev)", lambda: _llm(p_start, p_end), {}),
                "referrers": referrers,
                "emerging_ai_surfaces": emerging,
            }

            # ---- Google Ads (account-wide, effectively US) ----
            ads_block = {
                "campaigns": _batch("ads campaigns",
                    lambda: google_ads.fetch_campaigns(t_start, t_end), []),
                "search_terms": _batch("ads search terms",
                    lambda: google_ads.fetch_search_terms(t_start, t_end), []),
            }

            # ---- 4-week trend (top-line totals only; insight fuel + RAG backbone) ----
            from mcp_server.tools._shared import four_week_trend

            def _organic_sessions(channels):
                for c in channels or []:
                    if (c.get("sessionDefaultChannelGroup") or "").lower() == "organic search":
                        return c.get("sessions", 0) or 0
                return 0

            def _ads_totals(rows):
                return {
                    "cost": round(sum(float(r.get("cost", 0) or 0) for r in (rows or [])), 2),
                    "conversions": round(sum(float(r.get("conversions", 0) or 0) for r in (rows or [])), 2),
                }

            weekly = []  # oldest -> newest
            for n in range(4, 0, -1):
                ws, we, _, _ = week_boundaries(week_ending, n)
                w_gsc_end = min(we, gsc_horizon)
                g = _batch(f"trend gsc w{n}", lambda ws=ws, we=w_gsc_end: _gsc_totals(ws, we), {})
                ch = _batch(f"trend ga4 w{n}",
                    lambda ws=ws, we=we: ga4.fetch_channel_breakdown(ws, we, country=us), [])
                bp = _batch(f"trend bing w{n}",
                    lambda ws=ws, we=we: bing.fetch_bing_top_pages(ws, we), [])
                ad = _batch(f"trend ads w{n}",
                    lambda ws=ws, we=we: google_ads.fetch_campaigns(ws, we), [])
                weekly.append({
                    "week": f"{ws} to {we}",
                    "gsc_clicks": g.get("clicks", 0) or 0,
                    "organic_sessions": _organic_sessions(ch),
                    "bing_clicks": sum(int(r.get("clicks", 0) or 0) for r in (bp or [])),
                    "ads_cost": _ads_totals(ad)["cost"],
                    "ads_conversions": _ads_totals(ad)["conversions"],
                })

            trend_block = {
                "weeks": weekly,
                "gsc_clicks": four_week_trend([w["gsc_clicks"] for w in weekly]),
                "organic_sessions": four_week_trend([w["organic_sessions"] for w in weekly]),
                "bing_clicks": four_week_trend([w["bing_clicks"] for w in weekly]),
                "ads_cost": four_week_trend([w["ads_cost"] for w in weekly]),
                "ads_conversions": four_week_trend([w["ads_conversions"] for w in weekly]),
            }

            # ---- Cross-reference: Bing ranks top-10 where Google ranks 30+ ----
            g_pos = {}
            for r in gsc_block.get("top_queries", []):
                q = r.get("query")
                if q:
                    g_pos[q.lower()] = r.get("position", 0)
            bing_leads_google = []
            for r in bing_block.get("top_queries", []):
                q = (r.get("query") or "").lower()
                bpos = r.get("position", 0) or 0
                gpos = g_pos.get(q)
                if q and bpos and bpos <= 10 and gpos and gpos >= 30:
                    bing_leads_google.append({
                        "query": r.get("query"), "bing_position": bpos,
                        "google_position": gpos, "gap": round(gpos - bpos, 1),
                    })
            bing_leads_google.sort(key=lambda x: x["gap"], reverse=True)

            return ok({
                "target_week": f"{t_start} to {t_end}",
                "prev_week": f"{p_start} to {p_end}",
                "gsc": gsc_block,
                "bing": bing_block,
                "ga4": ga4_block,
                "ads": ads_block,
                "trend": trend_block,
                "bing_leads_google": bing_leads_google,
                "complete": not warnings,
                "warnings": warnings,
            })
        except Exception as ex:
            return err("traffic_report_datapack", ex)
