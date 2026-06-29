"""Bing Webmaster Tools API client."""

import logging
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import requests

from mcp_server import config
from mcp_server.cache import cached

logger = logging.getLogger(__name__)

_BING_TTL = 86_400  # 24 hours

_BASE = "https://ssl.bing.com/webmaster/api.svc/json"
_HEADERS = {"Accept": "application/json"}

# Matches /Date(1234567890000-0800)/ or /Date(1234567890000)/
_MS_DATE_RE = re.compile(r"/Date\((\d+)[^)]*\)/")


def _parse_ms_date(ms_date_str: str) -> date | None:
    """Parse Microsoft JSON date format /Date(epoch_ms+offset)/ to a date."""
    m = _MS_DATE_RE.search(ms_date_str or "")
    if not m:
        return None
    return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc).date()


def _filter_rows_by_date(rows: list[dict], start: date, end: date) -> list[dict]:
    """Filter Bing API rows to those whose week overlaps the requested range."""
    range_start = start - timedelta(days=6)
    filtered = []
    for row in rows:
        row_date = _parse_ms_date(row.get("Date", ""))
        if row_date is None:
            continue
        if range_start <= row_date <= end:
            filtered.append(row)
    return filtered


def _get(endpoint: str, params: dict):
    """Make a GET request to the Bing Webmaster API."""
    if not config.BING_API_KEY:
        logger.warning("BING_API_KEY not set — skipping Bing data")
        return []
    params["apikey"] = config.BING_API_KEY
    try:
        r = requests.get(f"{_BASE}/{endpoint}", params=params, headers=_HEADERS, timeout=15)
        r.raise_for_status()
        return r.json().get("d", [])
    except Exception as e:
        logger.warning(f"Bing API error ({endpoint}): {e}")
        return []


@cached("bing", ttl=_BING_TTL)
def fetch_bing_top_queries(
    start: date, end: date, site_url: str | None = None
) -> list[dict]:
    """Fetch query stats from Bing Webmaster Tools for US traffic."""
    site = site_url or config.GSC_SITE_URL
    data = _get("GetQueryStats", {
        "siteUrl": site,
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "country": "us",
    })

    if not isinstance(data, list):
        data = []
    data = _filter_rows_by_date(data, start, end)

    agg: dict[str, dict] = defaultdict(
        lambda: {"clicks": 0, "impressions": 0, "position_sum": 0.0, "position_count": 0}
    )
    for row in data:
        q = row.get("Query", "")
        if not q:
            continue
        bucket = agg[q]
        bucket["clicks"] += row.get("Clicks") or 0
        bucket["impressions"] += row.get("Impressions") or 0
        pos = row.get("AvgImpressionPosition") or 0.0
        if pos > 0:
            bucket["position_sum"] += pos
            bucket["position_count"] += 1

    rows = []
    for query, vals in agg.items():
        impr = vals["impressions"]
        clicks = vals["clicks"]
        avg_pos = vals["position_sum"] / vals["position_count"] if vals["position_count"] > 0 else 0.0
        rows.append({
            "query": query,
            "clicks": clicks,
            "impressions": impr,
            "ctr": round(clicks / impr, 4) if impr > 0 else 0.0,
            "position": round(avg_pos, 1),
        })
    return sorted(rows, key=lambda x: x["clicks"], reverse=True)


def fetch_bing_query_to_pages(
    query: str, start: date, end: date, site_url: str | None = None
) -> list[dict]:
    """Pages that ranked for a specific query (Bing GetQueryPageStats)."""
    site = site_url or config.GSC_SITE_URL
    data = _get("GetQueryPageStats", {
        "siteUrl": site,
        "query": query,
        "country": "us",
    })
    if not isinstance(data, list):
        data = []
    data = _filter_rows_by_date(data, start, end)

    agg: dict[str, dict] = defaultdict(
        lambda: {"clicks": 0, "impressions": 0, "position_sum": 0.0, "position_count": 0}
    )
    for row in data:
        url = row.get("Query") or row.get("Url") or row.get("Page") or ""
        if not url:
            continue
        b = agg[url]
        b["clicks"] += row.get("Clicks") or 0
        b["impressions"] += row.get("Impressions") or 0
        pos = row.get("AvgImpressionPosition") or 0.0
        if pos > 0:
            b["position_sum"] += pos
            b["position_count"] += 1

    rows = []
    for url, vals in agg.items():
        impr = vals["impressions"]
        clicks = vals["clicks"]
        avg_pos = vals["position_sum"] / vals["position_count"] if vals["position_count"] else 0.0
        rows.append({
            "page": url, "clicks": clicks, "impressions": impr,
            "ctr": round(clicks / impr, 4) if impr else 0.0,
            "position": round(avg_pos, 1),
        })
    return sorted(rows, key=lambda x: x["clicks"], reverse=True)


def fetch_bing_page_to_queries(
    page_url: str, start: date, end: date, site_url: str | None = None
) -> list[dict]:
    """Queries that drove a specific page (Bing GetPageQueryStats)."""
    site = site_url or config.GSC_SITE_URL
    data = _get("GetPageQueryStats", {
        "siteUrl": site,
        "page": page_url,
        "country": "us",
    })
    if not isinstance(data, list):
        data = []
    data = _filter_rows_by_date(data, start, end)

    agg: dict[str, dict] = defaultdict(
        lambda: {"clicks": 0, "impressions": 0, "position_sum": 0.0, "position_count": 0}
    )
    for row in data:
        q = row.get("Query") or ""
        if not q:
            continue
        b = agg[q]
        b["clicks"] += row.get("Clicks") or 0
        b["impressions"] += row.get("Impressions") or 0
        pos = row.get("AvgImpressionPosition") or 0.0
        if pos > 0:
            b["position_sum"] += pos
            b["position_count"] += 1

    rows = []
    for q, vals in agg.items():
        impr = vals["impressions"]
        clicks = vals["clicks"]
        avg_pos = vals["position_sum"] / vals["position_count"] if vals["position_count"] else 0.0
        rows.append({
            "query": q, "clicks": clicks, "impressions": impr,
            "ctr": round(clicks / impr, 4) if impr else 0.0,
            "position": round(avg_pos, 1),
        })
    return sorted(rows, key=lambda x: x["clicks"], reverse=True)


@cached("bing", ttl=_BING_TTL)
def fetch_bing_top_pages(
    start: date, end: date, site_url: str | None = None
) -> list[dict]:
    """Fetch page stats from Bing Webmaster Tools for US traffic."""
    site = site_url or config.GSC_SITE_URL
    data = _get("GetPageStats", {
        "siteUrl": site,
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
        "country": "us",
    })

    if not isinstance(data, list):
        data = []
    data = _filter_rows_by_date(data, start, end)

    agg: dict[str, dict] = defaultdict(lambda: {"clicks": 0, "impressions": 0})
    for row in data:
        url = row.get("Query") or row.get("Url") or row.get("Page") or ""
        if not url:
            continue
        agg[url]["clicks"] += row.get("Clicks") or 0
        agg[url]["impressions"] += row.get("Impressions") or 0

    rows = []
    for url, vals in agg.items():
        rows.append({
            "page": url,
            "clicks": vals["clicks"],
            "impressions": vals["impressions"],
        })
    return sorted(rows, key=lambda x: x["clicks"], reverse=True)


# ---------------------------------------------------------------------------
# Keyword / topical authority
# ---------------------------------------------------------------------------

def fetch_bing_keywords(
    start: date, end: date, site_url: str | None = None,
    country: str = "us", language: str = "en-US",
) -> list[dict]:
    """Keyword impressions Bing associates with the site (topical signal)."""
    site = site_url or config.GSC_SITE_URL
    data = _get("GetKeyword", {
        "siteUrl": site,
        "country": country,
        "language": language,
        "startDate": start.isoformat(),
        "endDate": end.isoformat(),
    })
    if not isinstance(data, list):
        return []

    rows = []
    for row in data:
        keyword = row.get("Keyword") or row.get("Query") or ""
        if not keyword:
            continue
        rows.append({
            "keyword": keyword,
            "impressions": row.get("Impressions") or 0,
            "clicks": row.get("Clicks") or 0,
            "position": round(row.get("AvgImpressionPosition") or 0.0, 1),
        })
    return sorted(rows, key=lambda x: x["impressions"], reverse=True)


def fetch_bing_related_keywords(
    keyword: str, site_url: str | None = None,
    country: str = "us", language: str = "en-US",
    start: date | None = None, end: date | None = None,
) -> list[dict]:
    """Related keywords Bing associates with a seed keyword for this site."""
    from datetime import date as _date
    site = site_url or config.GSC_SITE_URL
    today = _date.today()
    params = {
        "siteUrl": site,
        "keyword": keyword,
        "country": country,
        "language": language,
        "startDate": (start or (today - timedelta(days=28))).isoformat(),
        "endDate": (end or today).isoformat(),
    }
    data = _get("GetRelatedKeywords", params)
    if not isinstance(data, list):
        return []

    rows = []
    for row in data:
        kw = row.get("Keyword") or row.get("Query") or ""
        if not kw:
            continue
        rows.append({
            "keyword": kw,
            "impressions": row.get("Impressions") or 0,
            "clicks": row.get("Clicks") or 0,
            "position": round(row.get("AvgImpressionPosition") or 0.0, 1),
        })
    return sorted(rows, key=lambda x: x["impressions"], reverse=True)


# ---------------------------------------------------------------------------
# Crawl health
# ---------------------------------------------------------------------------

# Bing CrawlIssues bitmask flags (from the API enum)
_CRAWL_ISSUE_FLAGS: list[tuple[int, str]] = [
    (1, "dns_error"),
    (2, "robots_txt_blocked"),
    (4, "not_found_404"),
    (8, "timeout"),
    (16, "http_error"),
    (32, "malformed_url"),
    (64, "redirect_loop"),
]


def _decode_crawl_issues(flags: int | None) -> list[str]:
    if not flags:
        return []
    return [label for bit, label in _CRAWL_ISSUE_FLAGS if flags & bit]


def fetch_bing_crawl_stats(site_url: str | None = None) -> list[dict]:
    """Weekly crawl statistics time-series from Bing."""
    site = site_url or config.GSC_SITE_URL
    data = _get("GetCrawlStats", {"siteUrl": site})
    if not isinstance(data, list):
        return []

    rows = []
    for row in data:
        week_date = _parse_ms_date(row.get("CrawlDate") or row.get("Date") or "")
        rows.append({
            "week": week_date.isoformat() if week_date else None,
            "crawled_pages": row.get("CrawledPages") or row.get("InCrawlIndex") or 0,
            "in_index": row.get("InIndex") or 0,
            "dns_errors": row.get("DnsErrors") or 0,
            "connect_errors": row.get("ConnectErrors") or 0,
            "http_errors": row.get("HttpErrors") or 0,
            "timeout_errors": row.get("TimeoutErrors") or 0,
            "robots_blocked": row.get("RobotsBlocked") or 0,
        })
    return sorted(rows, key=lambda x: x["week"] or "", reverse=True)


def fetch_bing_crawl_issues(site_url: str | None = None) -> list[dict]:
    """List of URLs with crawl issues reported by Bing."""
    site = site_url or config.GSC_SITE_URL
    data = _get("GetCrawlIssues", {"siteUrl": site})
    if not isinstance(data, list):
        return []

    rows = []
    for row in data:
        url = row.get("Url") or row.get("Page") or ""
        if not url:
            continue
        flags = row.get("CrawlIssues") or row.get("Issues") or 0
        rows.append({
            "url": url,
            "issues": _decode_crawl_issues(flags),
            "raw_flags": flags,
            "last_crawled": _parse_ms_date(
                row.get("LastCrawlDate") or row.get("Date") or ""
            ),
        })
    return rows
