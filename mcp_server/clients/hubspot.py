"""HubSpot CRM API client (strictly READ-ONLY)."""

import datetime
import logging
import re
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from mcp_server import config
from mcp_server.cache import cached_breaker

logger = logging.getLogger(__name__)

_HS_TTL = 900  # 15 minutes

_BASE = "https://api.hubapi.com"
_session_cache = None

# (connect, read) timeouts in seconds. A healthy HubSpot call returns in <1s;
# these bounds turn a stalled socket into a fast, catchable error instead of a
# hang that runs until Cloud Run's 300s request timeout (and blows past the MCP
# client timeout, which is what made the report data-packs appear to "hang").
_TIMEOUT = (5, 25)
# The report data-packs enrich deals concurrently, so several requests are in
# flight at once — size the connection pool to match the worker count.
_POOL_SIZE = 24


class _TimeoutSession(requests.Session):
    """requests.Session that applies a default per-request timeout.

    requests has no session-level timeout, so without this every call site would
    need its own timeout= or hang forever on a stalled socket. Overriding request
    covers all call sites at once. An explicit timeout= still wins via setdefault.
    """

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", _TIMEOUT)
        return super().request(*args, **kwargs)


def _session() -> requests.Session:
    """Get a cached session with auth headers, bounded timeouts, and retries.

    All HubSpot access here is strictly read-only (GET + idempotent search POST),
    so retrying on 429/5xx is safe and keeps data complete under the concurrent
    fan-out the data-packs do: a throttled request is retried (honouring
    Retry-After) rather than silently dropped.
    """
    global _session_cache
    if _session_cache is None:
        if not config.HUBSPOT_PAT:
            raise ValueError("HUBSPOT_PAT not set")
        session = _TimeoutSession()
        session.headers.update({
            "Authorization": f"Bearer {config.HUBSPOT_PAT}",
            "Content-Type": "application/json",
        })
        retry = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET", "POST"]),  # POST = read-only search
            respect_retry_after_header=True,
            raise_on_status=False,  # let existing status checks handle the final response
        )
        adapter = HTTPAdapter(
            max_retries=retry, pool_connections=_POOL_SIZE, pool_maxsize=_POOL_SIZE,
        )
        session.mount("https://", adapter)
        _session_cache = session
    return _session_cache


def strip_html(text: str) -> str:
    """Strip HTML tags and decode entities."""
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    for old, new in [("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"),
                     ("&nbsp;", " "), ("&#x27;", "'"), ("&quot;", '"')]:
        text = text.replace(old, new)
    return text.strip()


def _check_404(r, object_type: str, object_id: str) -> None:
    """Raise a descriptive ValueError on 404 instead of a generic HTTPError."""
    if r.status_code == 404:
        others = [t for t in ("deals", "companies", "contacts") if t != object_type]
        raise ValueError(
            f"{object_type.rstrip('s').capitalize()} ID {object_id!r} not found. "
            f"If this ID came from a {others[0]} or {others[1]} lookup, pass it to "
            f"hubspot_get_{others[0].rstrip('s')} or hubspot_get_{others[1].rstrip('s')} instead. "
            "Use hubspot_resolve_id to identify what object type an unknown ID belongs to."
        )
    r.raise_for_status()


@cached_breaker("hubspot", "hubspot", ttl=_HS_TTL)
def get_company(company_id: str, properties: list[str]) -> dict:
    """GET a company by ID with specified properties."""
    props = ",".join(properties)
    r = _session().get(f"{_BASE}/crm/v3/objects/companies/{company_id}?properties={props}")
    _check_404(r, "companies", company_id)
    data = r.json()
    result = {"id": data.get("id", company_id)}
    result.update(data.get("properties", {}))
    return result


@cached_breaker("hubspot", "hubspot", ttl=_HS_TTL)
def get_contact(contact_id: str, properties: list[str]) -> dict:
    """GET a contact by ID with specified properties."""
    props = ",".join(properties)
    r = _session().get(f"{_BASE}/crm/v3/objects/contacts/{contact_id}?properties={props}")
    _check_404(r, "contacts", contact_id)
    data = r.json()
    result = {"id": data.get("id", contact_id)}
    result.update(data.get("properties", {}))
    return result


@cached_breaker("hubspot", "hubspot", ttl=_HS_TTL)
def get_deal(deal_id: str, properties: list[str]) -> dict:
    """GET a deal by ID with specified properties."""
    props = ",".join(properties)
    r = _session().get(f"{_BASE}/crm/v3/objects/deals/{deal_id}?properties={props}")
    _check_404(r, "deals", deal_id)
    data = r.json()
    result = {"id": data.get("id", deal_id)}
    result.update(data.get("properties", {}))
    return result


def _won_stage_ids_from_pipelines(payload: dict) -> list[str]:
    """Extract genuine 'Closed Won' deal-stage IDs from a /crm/v3/pipelines/deals body.

    A stage is a sales win when it is a closed stage labelled exactly "Closed Won"
    (case/whitespace-insensitive). We match on the LABEL, not on
    metadata.probability: in Acme's HubSpot, probability == 1.0 is set on
    several non-won closed stages too — "Implementation" and "Partner Onboarded
    (Won)" in their own pipelines, and "Deal Revived" in the Nurture pipeline —
    so probability over-counts. The isClosed guard excludes a pending stage like
    "Soft Closed Won". Matching by label still works across every pipeline that
    has a real Closed Won stage.
    """
    won_ids = []
    for pipeline in payload.get("results", []):
        for stage in pipeline.get("stages", []):
            label = (stage.get("label") or "").strip().lower()
            is_closed = str(stage.get("metadata", {}).get("isClosed", "")).lower() == "true"
            if label == "closed won" and is_closed:
                won_ids.append(stage["id"])
    return won_ids


@cached_breaker("hubspot", "hubspot", ttl=_HS_TTL)
def get_won_stage_ids() -> list[str]:
    """Deal-stage IDs representing 'won' across all deal pipelines (cached)."""
    r = _session().get(f"{_BASE}/crm/v3/pipelines/deals")
    r.raise_for_status()
    return _won_stage_ids_from_pipelines(r.json())


def resolve_hubspot_id(unknown_id: str) -> dict:
    """Probe an unknown ID against deals, companies, and contacts to identify its type."""
    _NAME_PROPS = {
        "deals": "dealname",
        "companies": "name",
        "contacts": None,  # built from firstname + lastname
    }
    for obj_type in ("deals", "companies", "contacts"):
        r = _session().get(f"{_BASE}/crm/v3/objects/{obj_type}/{unknown_id}")
        if r.status_code == 200:
            p = r.json().get("properties", {})
            if obj_type == "contacts":
                name = f"{p.get('firstname') or ''} {p.get('lastname') or ''}".strip()
            else:
                name = p.get(_NAME_PROPS[obj_type]) or ""
            return {"id": unknown_id, "type": obj_type, "name": name}
        time.sleep(0.05)
    return {"id": unknown_id, "type": None, "error": "ID not found in deals, companies, or contacts"}


def search_deals(
    filter_groups: list[dict],
    properties: list[str],
    limit: int = 20,
    sort_by: str = "createdate",
    after: str = "",
) -> dict:
    """Search deals with HubSpot filter groups (POST, read-only search)."""
    return search_objects("deals", filter_groups, properties, limit, sort_by, after=after)


def get_company_contacts(company_id: str, limit: int = 5) -> list[dict]:
    """Get contacts associated with a company."""
    r = _session().get(f"{_BASE}/crm/v3/objects/companies/{company_id}/associations/contacts")
    r.raise_for_status()
    contact_ids = [str(c["id"]) for c in r.json().get("results", [])]

    default_props = [
        "firstname", "lastname", "email", "jobtitle",
        "hs_analytics_source", "hs_analytics_first_url", "hs_analytics_last_url",
        "hs_analytics_num_page_views",
    ]

    contacts = []
    for ctid in contact_ids[:limit]:
        time.sleep(0.1)
        r2 = _session().get(
            f"{_BASE}/crm/v3/objects/contacts/{ctid}?properties={','.join(default_props)}"
        )
        if r2.status_code != 200:
            continue
        cp = r2.json().get("properties", {})
        contacts.append({
            "id": ctid,
            "name": f"{cp.get('firstname', '') or ''} {cp.get('lastname', '') or ''}".strip(),
            "email": cp.get("email") or "",
            "title": cp.get("jobtitle") or "",
            "source": cp.get("hs_analytics_source") or "",
            "first_url": cp.get("hs_analytics_first_url") or "",
            "last_url": cp.get("hs_analytics_last_url") or "",
            "page_views": cp.get("hs_analytics_num_page_views") or "",
        })

    return contacts


def get_company_notes(company_id: str, limit: int = 8) -> list[dict]:
    """Get notes associated with a company."""
    r = _session().get(f"{_BASE}/crm/v3/objects/companies/{company_id}/associations/notes")
    r.raise_for_status()
    note_ids = [str(n["id"]) for n in r.json().get("results", [])]

    notes = []
    for nid in note_ids[:limit]:
        time.sleep(0.1)
        r2 = _session().get(
            f"{_BASE}/crm/v3/objects/notes/{nid}?properties=hs_timestamp,hs_note_body"
        )
        if r2.status_code != 200:
            continue
        np = r2.json().get("properties", {})
        body = strip_html(np.get("hs_note_body"))
        if body:
            notes.append({
                "timestamp": np.get("hs_timestamp", ""),
                "body": body,
            })

    return notes


def get_company_meetings(company_id: str, limit: int = 8) -> list[dict]:
    """Get meetings associated with a company."""
    r = _session().get(f"{_BASE}/crm/v3/objects/companies/{company_id}/associations/meetings")
    r.raise_for_status()
    meeting_ids = [str(m["id"]) for m in r.json().get("results", [])]

    meetings = []
    for mid in meeting_ids[:limit]:
        time.sleep(0.1)
        r2 = _session().get(
            f"{_BASE}/crm/v3/objects/meetings/{mid}?properties=hs_timestamp,hs_meeting_title,hs_meeting_body,hs_meeting_outcome"
        )
        if r2.status_code != 200:
            continue
        mp = r2.json().get("properties", {})
        meetings.append({
            "timestamp": mp.get("hs_timestamp", ""),
            "title": mp.get("hs_meeting_title") or "",
            "outcome": mp.get("hs_meeting_outcome") or "",
            "body": strip_html(mp.get("hs_meeting_body")),
        })

    return meetings


@cached_breaker("hubspot", "hubspot", ttl=_HS_TTL)
def search_objects(
    object_type: str,
    filter_groups: list[dict],
    properties: list[str],
    limit: int = 50,
    sort_by: str = "createdate",
    direction: str = "DESCENDING",
    after: str = "",
) -> dict:
    """Generic search across crm/v3/objects/{type}/search. Returns results + next_cursor."""
    payload = {
        "filterGroups": filter_groups,
        "properties": properties,
        "sorts": [{"propertyName": sort_by, "direction": direction}],
        "limit": min(limit, 100),
    }
    if after:
        payload["after"] = after
    r = _session().post(f"{_BASE}/crm/v3/objects/{object_type}/search", json=payload)
    r.raise_for_status()
    data = r.json()
    out = []
    for obj in data.get("results", []):
        entry = {"id": obj.get("id", "")}
        entry.update(obj.get("properties", {}))
        out.append(entry)
    next_cursor = data.get("paging", {}).get("next", {}).get("after")
    return {"results": out, "next_cursor": next_cursor}


def search_contacts(
    filter_groups: list[dict], properties: list[str],
    limit: int = 50, sort_by: str = "createdate", after: str = "",
) -> dict:
    return search_objects("contacts", filter_groups, properties, limit, sort_by, after=after)


def search_companies(
    filter_groups: list[dict], properties: list[str],
    limit: int = 50, sort_by: str = "createdate", after: str = "",
) -> dict:
    return search_objects("companies", filter_groups, properties, limit, sort_by, after=after)


def search_meetings(
    filter_groups: list[dict], properties: list[str],
    limit: int = 50, sort_by: str = "hs_timestamp", after: str = "",
) -> dict:
    return search_objects("meetings", filter_groups, properties, limit, sort_by, after=after)


def get_associations(
    from_type: str, from_id: str, to_type: str, limit: int = 100,
) -> list[str]:
    """Return list of associated object IDs."""
    r = _session().get(
        f"{_BASE}/crm/v3/objects/{from_type}/{from_id}/associations/{to_type}?limit={limit}"
    )
    if r.status_code != 200:
        return []
    return [str(item["id"]) for item in r.json().get("results", [])]


def get_deal_associations(deal_id: str) -> dict:
    """Return contacts + companies associated with a deal."""
    return {
        "deal_id": deal_id,
        "contact_ids": get_associations("deals", deal_id, "contacts"),
        "company_ids": get_associations("deals", deal_id, "companies"),
    }


def get_contact_associations(contact_id: str) -> dict:
    """Return companies + deals associated with a contact."""
    return {
        "contact_id": contact_id,
        "company_ids": get_associations("contacts", contact_id, "companies"),
        "deal_ids": get_associations("contacts", contact_id, "deals"),
    }


def get_company_deals(company_id: str, properties: list[str] | None = None) -> list[dict]:
    """Hydrated deals associated with a company."""
    deal_ids = get_associations("companies", company_id, "deals")
    props = properties or [
        "dealname", "amount", "dealstage", "pipeline", "createdate", "closedate", "primary_source",
    ]
    deals = []
    for did in deal_ids:
        time.sleep(0.1)
        try:
            deals.append(get_deal(did, props))
        except Exception as e:
            logger.warning(f"failed deal {did}: {e}")
    return deals


def get_contact_form_submissions(contact_id: str, limit: int = 50) -> list[dict]:
    """Form submission events for a contact, including field values when available.

    Strategy:
    1. Contact profile (formSubmissionMode=all) → reliable form-id + timestamp per submission
    2. Forms API filtered by vid → field values for that specific contact
    3. Falls back to timestamp matching (5-min window) if vid filter returns nothing
    """
    profile_r = _session().get(
        f"{_BASE}/contacts/v1/contact/vid/{contact_id}/profile?formSubmissionMode=all"
    )
    if profile_r.status_code != 200:
        return []

    profile_subs = profile_r.json().get("form-submissions", [])[:limit]
    form_cache: dict[str, list[dict]] = {}
    out = []

    for sub in profile_subs:
        form_id = sub.get("form-id") or ""
        ts_ms = sub.get("timestamp", 0)

        field_values: dict = {}
        if form_id:
            if form_id not in form_cache:
                time.sleep(0.1)
                # Try contact-filtered fetch first (vid param)
                r = _session().get(
                    f"{_BASE}/form-integrations/v1/submissions/forms/{form_id}"
                    f"?limit=50&vid={contact_id}"
                )
                results = r.json().get("results", []) if r.status_code == 200 else []
                if not results:
                    # Fall back to unfiltered, match by timestamp
                    r2 = _session().get(
                        f"{_BASE}/form-integrations/v1/submissions/forms/{form_id}?limit=50"
                    )
                    results = r2.json().get("results", []) if r2.status_code == 200 else []
                form_cache[form_id] = results

            form_subs = form_cache[form_id]
            if form_subs and ts_ms:
                best = min(form_subs, key=lambda s: abs(s.get("submittedAt", 0) - ts_ms))
                if abs(best.get("submittedAt", 0) - ts_ms) <= 300_000:  # 5-min window
                    field_values = {
                        v["name"]: v.get("value", "")
                        for v in best.get("values", [])
                        if v.get("name")
                    }

        timestamp = ""
        if ts_ms:
            timestamp = datetime.datetime.fromtimestamp(
                ts_ms / 1000, tz=datetime.timezone.utc
            ).isoformat()

        out.append({
            "timestamp": timestamp,
            "form_id": form_id,
            "form_title": sub.get("title") or "",
            "page_url": sub.get("page-url") or "",
            "page_title": sub.get("page-title") or "",
            "field_values": field_values,
        })
    return out


def get_contact_email_engagement(contact_id: str, limit: int = 50) -> list[dict]:
    """Email opens/clicks for a contact (best-effort across event types)."""
    out = []
    for ev_type in ("e_opened_email", "e_clicked_email", "e_sent_email", "e_delivered_email"):
        url = (
            f"{_BASE}/events/v3/events?objectType=contact&objectId={contact_id}"
            f"&eventType={ev_type}&limit={min(limit, 50)}"
        )
        r = _session().get(url)
        if r.status_code != 200:
            continue
        for evt in r.json().get("results", []):
            props = evt.get("properties", {})
            out.append({
                "timestamp": evt.get("occurredAt", ""),
                "event_type": ev_type,
                "email_subject": props.get("hs_email_subject") or "",
                "campaign_id": props.get("hs_email_campaign_id") or "",
            })
        time.sleep(0.1)
    out.sort(key=lambda x: x["timestamp"], reverse=True)
    return out[:limit]


def get_contact_meetings(contact_id: str, limit: int = 20) -> list[dict]:
    """Meetings associated with a contact."""
    meeting_ids = get_associations("contacts", contact_id, "meetings", limit=limit)
    meetings = []
    for mid in meeting_ids[:limit]:
        time.sleep(0.1)
        r2 = _session().get(
            f"{_BASE}/crm/v3/objects/meetings/{mid}"
            f"?properties=hs_timestamp,hs_meeting_title,hs_meeting_outcome,hs_meeting_body"
        )
        if r2.status_code != 200:
            continue
        mp = r2.json().get("properties", {})
        meetings.append({
            "timestamp": mp.get("hs_timestamp", ""),
            "title": mp.get("hs_meeting_title") or "",
            "outcome": mp.get("hs_meeting_outcome") or "",
            "body": strip_html(mp.get("hs_meeting_body")),
        })
    return meetings


def get_deal_activity_timeline(deal_id: str, limit: int = 25) -> dict:
    """Notes + meetings + calls associated with a deal, sorted by time."""
    out = {"deal_id": deal_id, "notes": [], "meetings": [], "calls": []}

    note_ids = get_associations("deals", deal_id, "notes", limit=limit)
    for nid in note_ids[:limit]:
        time.sleep(0.1)
        r = _session().get(f"{_BASE}/crm/v3/objects/notes/{nid}?properties=hs_timestamp,hs_note_body")
        if r.status_code != 200:
            continue
        np = r.json().get("properties", {})
        body = strip_html(np.get("hs_note_body"))
        if body:
            out["notes"].append({"timestamp": np.get("hs_timestamp", ""), "body": body})

    mtg_ids = get_associations("deals", deal_id, "meetings", limit=limit)
    for mid in mtg_ids[:limit]:
        time.sleep(0.1)
        r = _session().get(
            f"{_BASE}/crm/v3/objects/meetings/{mid}"
            f"?properties=hs_timestamp,hs_meeting_title,hs_meeting_outcome"
        )
        if r.status_code != 200:
            continue
        mp = r.json().get("properties", {})
        out["meetings"].append({
            "timestamp": mp.get("hs_timestamp", ""),
            "title": mp.get("hs_meeting_title") or "",
            "outcome": mp.get("hs_meeting_outcome") or "",
        })

    call_ids = get_associations("deals", deal_id, "calls", limit=limit)
    for cid in call_ids[:limit]:
        time.sleep(0.1)
        r = _session().get(
            f"{_BASE}/crm/v3/objects/calls/{cid}"
            f"?properties=hs_timestamp,hs_call_title,hs_call_disposition,hs_call_duration"
        )
        if r.status_code != 200:
            continue
        cp = r.json().get("properties", {})
        out["calls"].append({
            "timestamp": cp.get("hs_timestamp", ""),
            "title": cp.get("hs_call_title") or "",
            "disposition": cp.get("hs_call_disposition") or "",
            "duration_ms": cp.get("hs_call_duration") or "",
        })

    return out


def get_pipeline_summary(
    filter_groups: list[dict], group_by: str, limit: int = 200,
) -> list[dict]:
    """Pull deals matching filters; aggregate count + amount by group_by property."""
    props = ["amount", "dealstage", "pipeline", "primary_source", "closedate", group_by]
    deals = search_objects("deals", filter_groups, list(set(props)), limit=limit, sort_by="createdate").get("results", [])
    buckets: dict[str, dict] = {}
    for d in deals:
        key = d.get(group_by) or "(unset)"
        b = buckets.setdefault(key, {"group": key, "deal_count": 0, "amount_sum": 0.0})
        b["deal_count"] += 1
        try:
            b["amount_sum"] += float(d.get("amount") or 0)
        except (TypeError, ValueError):
            pass
    return sorted(buckets.values(), key=lambda r: r["deal_count"], reverse=True)


def get_field_coverage(
    object_type: str, properties: list[str], sample_size: int = 200,
) -> dict:
    """Sample N most recent records and report % populated for each property."""
    rows = search_objects(object_type, [], properties, limit=sample_size).get("results", [])
    total = len(rows)
    coverage = {}
    for p in properties:
        non_empty = sum(1 for r in rows if r.get(p) not in (None, "", []))
        coverage[p] = {
            "populated": non_empty,
            "total": total,
            "pct": round(non_empty / total * 100, 1) if total else 0.0,
        }
    return {"object_type": object_type, "sample_size": total, "coverage": coverage}


def get_property_distribution(
    object_type: str, property_name: str, sample_size: int = 500,
) -> dict:
    """Tally value counts for a property over recent records."""
    rows = search_objects(object_type, [], [property_name], limit=sample_size).get("results", [])
    counts: dict[str, int] = {}
    for r in rows:
        v = r.get(property_name)
        key = str(v) if v not in (None, "") else "(unset)"
        counts[key] = counts.get(key, 0) + 1
    distribution = sorted(
        [{"value": k, "count": v} for k, v in counts.items()],
        key=lambda x: x["count"], reverse=True,
    )
    return {
        "object_type": object_type, "property": property_name,
        "sample_size": len(rows), "distribution": distribution,
    }


def get_pages_to_deals(
    url_pattern: str, start_date: str | None = None, end_date: str | None = None,
    limit: int = 100,
) -> list[dict]:
    """Find contacts whose first/last URL contains a pattern, then their deals."""
    url_filter = {
        "filters": [
            {"propertyName": "hs_analytics_first_url", "operator": "CONTAINS_TOKEN", "value": url_pattern}
        ]
    }
    last_filter = {
        "filters": [
            {"propertyName": "hs_analytics_last_url", "operator": "CONTAINS_TOKEN", "value": url_pattern}
        ]
    }
    if start_date:
        url_filter["filters"].append({"propertyName": "createdate", "operator": "GTE", "value": start_date})
        last_filter["filters"].append({"propertyName": "createdate", "operator": "GTE", "value": start_date})
    if end_date:
        url_filter["filters"].append({"propertyName": "createdate", "operator": "LTE", "value": end_date})
        last_filter["filters"].append({"propertyName": "createdate", "operator": "LTE", "value": end_date})

    contact_props = [
        "firstname", "lastname", "email", "hs_analytics_first_url",
        "hs_analytics_last_url", "createdate",
    ]
    contacts = search_contacts(
        [url_filter, last_filter], contact_props, limit=limit, sort_by="createdate",
    ).get("results", [])

    out = []
    for c in contacts:
        time.sleep(0.1)
        deal_ids = get_associations("contacts", c["id"], "deals")
        deals_summary = []
        for did in deal_ids[:5]:
            try:
                deals_summary.append(get_deal(did, ["dealname", "amount", "dealstage", "primary_source"]))
            except Exception:
                continue
        out.append({
            "contact_id": c["id"],
            "name": f"{c.get('firstname') or ''} {c.get('lastname') or ''}".strip(),
            "email": c.get("email") or "",
            "first_url": c.get("hs_analytics_first_url") or "",
            "last_url": c.get("hs_analytics_last_url") or "",
            "deals": deals_summary,
        })
    return out


def get_contact_page_visits(contact_id: str, limit: int = 50) -> list[dict]:
    """Get page visit events for a contact."""
    base_url = f"{_BASE}/events/v3/events?objectType=contact&objectId={contact_id}&eventType=e_visited_page&limit={min(limit, 50)}"

    events = []
    url = base_url
    while len(events) < limit:
        r = _session().get(url)
        if r.status_code != 200:
            break
        data = r.json()
        for evt in data.get("results", []):
            props = evt.get("properties", {})
            events.append({
                "timestamp": evt.get("occurredAt", ""),
                "url": props.get("hs_url") or "",
                "title": props.get("hs_page_title") or "",
                "referrer": props.get("hs_referrer") or "",
                "source": props.get("hs_visit_source") or "",
                "device": props.get("hs_device_type") or "",
                "country": props.get("hs_country") or "",
            })

        after = data.get("paging", {}).get("next", {}).get("after")
        if not after:
            break
        url = f"{base_url}&after={after}"
        time.sleep(0.1)

    events.sort(key=lambda x: x["timestamp"])
    return events[:limit]
