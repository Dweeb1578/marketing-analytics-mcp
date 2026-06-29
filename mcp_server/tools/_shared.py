"""Shared helpers used by every tool module."""

import json
import logging
import re
from datetime import date, timedelta

logger = logging.getLogger("mcp_server")


def parse_dates(
    start_str: str, end_str: str, default_days: int = 28, lag_days: int = 0
) -> tuple[date, date]:
    """Parse date strings or default to last N days."""
    today = date.today()
    end = (
        date.fromisoformat(end_str)
        if end_str
        else today - timedelta(days=lag_days)
    )
    start = (
        date.fromisoformat(start_str)
        if start_str
        else end - timedelta(days=default_days)
    )
    return start, end


def week_boundaries(
    reference: str = "", weeks_back: int = 1
) -> tuple[date, date, date, date]:
    """Deterministic Monday–Sunday week math for the weekly reports.

    Returns ``(target_start, target_end, prev_start, prev_end)``.

    The "target week" is the most recent *fully elapsed* Monday–Sunday relative
    to ``reference`` (today if empty). The week containing ``reference`` is never
    the target, since it has not finished yet — even on a Sunday. ``weeks_back``
    shifts the target further into the past (2 = the week before last) so
    non-standard windows stay deterministic instead of being re-derived in prose.

    Args:
        reference: Anchor date YYYY-MM-DD (default: today).
        weeks_back: How many completed weeks back to target (default: 1).
    """
    if weeks_back < 1:
        raise ValueError("weeks_back must be >= 1")
    today = date.fromisoformat(reference) if reference else date.today()
    # weekday(): Mon=0 .. Sun=6. The last completed Sunday is always strictly
    # before today, so subtract weekday()+1 days to land on it.
    last_sunday = today - timedelta(days=today.weekday() + 1)
    target_end = last_sunday - timedelta(days=7 * (weeks_back - 1))
    target_start = target_end - timedelta(days=6)
    prev_end = target_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=6)
    return target_start, target_end, prev_start, prev_end


def four_week_trend(values: list[float], deadband: float = 0.05) -> dict:
    """Direction of a short weekly series (oldest -> newest).

    Compares the mean of the most-recent half to the mean of the older half.
    Movement inside +/- ``deadband`` (default 5%) is reported as "flat" so
    week-to-week noise does not read as a trend. Never raises on short/empty
    input — leadership reports must degrade, not crash.
    """
    series = [float(v or 0) for v in values]
    if len(series) < 2:
        return {"series": series, "direction": "flat", "pct_change": 0.0}
    mid = len(series) // 2
    older = series[:mid] or series[:1]
    recent = series[mid:]
    older_mean = sum(older) / len(older)
    recent_mean = sum(recent) / len(recent)
    if older_mean == 0:
        pct = 0.0 if recent_mean == 0 else 100.0
    else:
        pct = (recent_mean - older_mean) / older_mean * 100
    if abs(pct) < deadband * 100:
        direction = "flat"
    else:
        direction = "up" if pct > 0 else "down"
    return {"series": series, "direction": direction, "pct_change": round(pct, 1)}


_AI_NAME_TOKENS = (
    "gpt", "llm", "perplex", "gemini", "copilot", "claude",
    "chatgpt", "openai", "bard",
)


def looks_like_ai_surface(source: str) -> bool:
    """True if a referrer source looks like an AI assistant / LLM surface.

    Distinctive tokens (gpt, claude, perplex, ...) match as substrings. The bare
    "ai" token is matched only as a delimited segment (the ``.ai`` TLD or an
    ``ai`` label) so it never fires on "ai" buried inside ordinary words like
    "mail", "email", or "retail" — the false positive this guards against.
    """
    s = (source or "").lower()
    if not s:
        return False
    if any(t in s for t in _AI_NAME_TOKENS):
        return True
    return re.search(r"(?:^|[.\-_/])ai(?:$|[.\-_/])", s) is not None


def ok(data) -> str:
    return json.dumps(data, indent=2, default=str)


def err(tool: str, ex: Exception) -> str:
    logger.exception(f"Tool {tool} failed")
    return json.dumps({"error": str(ex), "tool": tool, "isError": True})


DEFAULT_BRAND_TERMS = ["acme"]


def branded_filter(brand_terms: list[str] | None, included: bool = True) -> list[dict]:
    """GSC dimensionFilterGroups payload matching/excluding brand terms in `query`."""
    terms = brand_terms or DEFAULT_BRAND_TERMS
    op = "includingRegex" if included else "excludingRegex"
    pattern = "|".join(re.escape(t) for t in terms if t)
    return [{
        "filters": [{
            "dimension": "query",
            "operator": op,
            "expression": pattern,
        }]
    }]


def country_filter(country: str) -> list[dict] | None:
    """GSC dimensionFilterGroups payload for a 3-letter country code (e.g. 'usa')."""
    if not country:
        return None
    return [{
        "filters": [{
            "dimension": "country",
            "operator": "equals",
            "expression": country.lower(),
        }]
    }]


def period_compare(
    fetch_fn,
    start_a,
    end_a,
    start_b,
    end_b,
    key_field: str,
    metrics: tuple[str, ...] = ("clicks", "impressions", "ctr", "position"),
    sort_by: str = "clicks_change",
    limit: int = 50,
) -> list[dict]:
    """Generic two-window diff. fetch_fn(start, end) -> list[dict] with key_field + metrics."""
    rows_a = fetch_fn(start_a, end_a) or []
    rows_b = fetch_fn(start_b, end_b) or []
    map_a = {r.get(key_field): r for r in rows_a if r.get(key_field) is not None}
    map_b = {r.get(key_field): r for r in rows_b if r.get(key_field) is not None}

    compared = []
    for key in set(map_a) | set(map_b):
        ra = map_a.get(key, {})
        rb = map_b.get(key, {})
        entry = {key_field: key}
        for m in metrics:
            va = ra.get(m, 0) or 0
            vb = rb.get(m, 0) or 0
            entry[f"p1_{m}"] = va
            entry[f"p2_{m}"] = vb
            entry[f"{m}_change"] = round(vb - va, 4)
            if va:
                entry[f"{m}_change_pct"] = round((vb - va) / va * 100, 1)
        compared.append(entry)

    compared.sort(key=lambda x: abs(x.get(sort_by, 0) or 0), reverse=True)
    return compared[:limit]
