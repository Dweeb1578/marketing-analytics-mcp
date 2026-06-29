"""Google Analytics 4 Data API client."""

import logging
from datetime import date
from urllib.parse import urlparse

from google.oauth2 import service_account
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import (
    RunReportRequest,
    DateRange,
    Dimension,
    Metric,
    FilterExpression,
    FilterExpressionList,
    Filter,
    OrderBy,
)

from mcp_server import config
from mcp_server.cache import cached_breaker

logger = logging.getLogger(__name__)

_GA4_TTL = 86_400  # 24 hours

_SCOPES = ["https://www.googleapis.com/auth/analytics.readonly"]
_client = None


def _get_client() -> BetaAnalyticsDataClient:
    global _client
    if _client is None:
        credentials = service_account.Credentials.from_service_account_file(
            config.SERVICE_ACCOUNT_PATH, scopes=_SCOPES
        )
        _client = BetaAnalyticsDataClient(credentials=credentials)
    return _client


def _property() -> str:
    return f"properties/{config.GA4_PROPERTY_ID}"


def _build_filter(country: str = "", channel: str = "") -> FilterExpression | None:
    """Build a combined filter expression for country and/or channel."""
    filters = []
    if country:
        filters.append(FilterExpression(
            filter=Filter(
                field_name="country",
                string_filter=Filter.StringFilter(
                    match_type=Filter.StringFilter.MatchType.EXACT,
                    value=country,
                ),
            )
        ))
    if channel:
        filters.append(FilterExpression(
            filter=Filter(
                field_name="sessionDefaultChannelGroup",
                string_filter=Filter.StringFilter(
                    match_type=Filter.StringFilter.MatchType.EXACT,
                    value=channel,
                ),
            )
        ))

    if not filters:
        return None
    if len(filters) == 1:
        return filters[0]
    # AND filter for multiple conditions
    return FilterExpression(and_group=FilterExpressionList(expressions=filters))


def run_report(
    start_date: date,
    end_date: date,
    metrics: list[str],
    dimensions: list[str] | None = None,
    dimension_filter: FilterExpression | None = None,
    order_by: list[OrderBy] | None = None,
    limit: int = 100,
) -> list[dict]:
    """Generic GA4 report runner. Returns list of row dicts."""
    if not config.GA4_PROPERTY_ID:
        logger.warning("GA4_PROPERTY_ID not set, skipping GA4 fetch")
        return []

    client = _get_client()

    request_kwargs = {
        "property": _property(),
        "date_ranges": [DateRange(start_date=start_date.isoformat(), end_date=end_date.isoformat())],
        "metrics": [Metric(name=m) for m in metrics],
        "limit": limit,
    }
    if dimensions:
        request_kwargs["dimensions"] = [Dimension(name=d) for d in dimensions]
    if dimension_filter:
        request_kwargs["dimension_filter"] = dimension_filter
    if order_by:
        request_kwargs["order_bys"] = order_by

    request = RunReportRequest(**request_kwargs)
    response = client.run_report(request)

    rows = []
    for row in response.rows:
        entry = {}
        if dimensions:
            for i, dim in enumerate(dimensions):
                entry[dim] = row.dimension_values[i].value
        for i, metric_name in enumerate(metrics):
            val = row.metric_values[i].value
            try:
                entry[metric_name] = int(val) if "." not in val else round(float(val), 4)
            except ValueError:
                entry[metric_name] = val
        rows.append(entry)

    return rows


@cached_breaker("ga4", "ga4", ttl=_GA4_TTL)
def fetch_site_engagement(
    start_date: date, end_date: date, country: str = "", channel: str = ""
) -> dict:
    """Fetch site engagement metrics, optionally filtered by country/channel."""
    metrics = [
        "sessions", "totalUsers", "newUsers", "engagementRate",
        "averageSessionDuration", "screenPageViewsPerSession", "bounceRate",
    ]
    dim_filter = _build_filter(country, channel)
    rows = run_report(start_date, end_date, metrics=metrics, dimension_filter=dim_filter)
    return rows[0] if rows else {m: 0 for m in metrics}


def _url_to_path(url: str) -> str:
    """Reduce a HubSpot first_url (may lack scheme, carry a domain, or be path-only)
    to a bare path for GA4's `pagePath` dimension. '' → '/'."""
    u = (url or "").strip()
    if not u:
        return "/"
    if "://" not in u and not u.startswith("/"):
        u = "//" + u  # let urlparse treat the leading segment as the netloc, not the path
    path = urlparse(u).path or "/"
    return path if path.startswith("/") else "/" + path


@cached_breaker("ga4", "ga4", ttl=_GA4_TTL)
def fetch_page_engagement(start_date: date, end_date: date, url: str) -> dict:
    """Engagement metrics for the single page (by path) a lead landed on.

    A page-quality signal for the demo report's per-lead block. Filters on
    `pagePath` EXACT-matched to the URL's path; returns zeros if the page had no
    sessions in the window. Echoes the resolved `page_path` for traceability.
    """
    metrics = [
        "sessions", "totalUsers", "engagementRate",
        "averageSessionDuration", "screenPageViewsPerSession", "bounceRate",
    ]
    path = _url_to_path(url)
    dim_filter = FilterExpression(filter=Filter(
        field_name="pagePath",
        string_filter=Filter.StringFilter(
            match_type=Filter.StringFilter.MatchType.EXACT, value=path,
        ),
    ))
    rows = run_report(start_date, end_date, metrics=metrics, dimension_filter=dim_filter)
    out = rows[0] if rows else {m: 0 for m in metrics}
    out["page_path"] = path
    return out


@cached_breaker("ga4", "ga4", ttl=_GA4_TTL)
def fetch_channel_breakdown(
    start_date: date, end_date: date, country: str = ""
) -> list[dict]:
    """Fetch traffic breakdown by channel group."""
    metrics = [
        "sessions", "totalUsers", "newUsers", "engagementRate",
        "averageSessionDuration", "bounceRate", "keyEvents",
    ]
    dim_filter = _build_filter(country)
    return run_report(
        start_date, end_date,
        metrics=metrics,
        dimensions=["sessionDefaultChannelGroup"],
        dimension_filter=dim_filter,
        order_by=[OrderBy(metric=OrderBy.MetricOrderBy(metric_name="sessions"), desc=True)],
        limit=15,
    )


def _string_filter(field: str, value: str) -> FilterExpression:
    return FilterExpression(filter=Filter(
        field_name=field,
        string_filter=Filter.StringFilter(
            match_type=Filter.StringFilter.MatchType.EXACT, value=value,
        ),
    ))


def _in_list_filter(field: str, values: list[str]) -> FilterExpression:
    if not values:
        raise ValueError("_in_list_filter: values must be non-empty")
    return FilterExpression(filter=Filter(
        field_name=field,
        in_list_filter=Filter.InListFilter(values=values),
    ))


def _and_filters(*filters: FilterExpression) -> FilterExpression | None:
    fs = [f for f in filters if f is not None]
    if not fs:
        return None
    if len(fs) == 1:
        return fs[0]
    return FilterExpression(and_group=FilterExpressionList(expressions=fs))


@cached_breaker("ga4", "ga4", ttl=_GA4_TTL)
def fetch_metric_totals(
    start_date: date, end_date: date,
    metrics: list[str], country: str = "", channel: str = "",
) -> dict:
    """Single-row totals for the given metrics over the period."""
    dim_filter = _build_filter(country, channel)
    rows = run_report(start_date, end_date, metrics=metrics, dimension_filter=dim_filter, limit=1)
    if rows:
        return {m: rows[0].get(m, 0) for m in metrics}
    return {m: 0 for m in metrics}


@cached_breaker("ga4", "ga4", ttl=_GA4_TTL)
def fetch_pages_by_dimension(
    start_date: date, end_date: date,
    extra_dim: str,
    metrics: list[str] | None = None,
    country: str = "", channel: str = "",
    limit: int = 50,
) -> list[dict]:
    """Top landing pages broken out by an extra dimension (source, medium, country)."""
    metrics = metrics or ["sessions", "totalUsers", "engagementRate", "keyEvents"]
    dim_filter = _build_filter(country, channel)
    return run_report(
        start_date, end_date,
        metrics=metrics,
        dimensions=["landingPagePlusQueryString", extra_dim],
        dimension_filter=dim_filter,
        order_by=[OrderBy(metric=OrderBy.MetricOrderBy(metric_name="sessions"), desc=True)],
        limit=limit,
    )


def fetch_top_pages(
    start_date: date, end_date: date, limit: int = 30,
    country: str = "", channel: str = ""
) -> list[dict]:
    """Fetch top landing pages by sessions."""
    metrics = [
        "sessions", "totalUsers", "engagementRate",
        "averageSessionDuration", "bounceRate", "keyEvents",
    ]
    dim_filter = _build_filter(country, channel)
    return run_report(
        start_date, end_date,
        metrics=metrics,
        dimensions=["landingPagePlusQueryString"],
        dimension_filter=dim_filter,
        order_by=[OrderBy(metric=OrderBy.MetricOrderBy(metric_name="sessions"), desc=True)],
        limit=limit,
    )
