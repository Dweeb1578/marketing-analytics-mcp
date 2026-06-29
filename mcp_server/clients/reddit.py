"""Supabase-backed read client for the Reddit engagement queue.

The Reddit monitor pipeline (separate repo) fetches posts + in-thread comments,
classifies them, and writes to `reddit_hits` + `reddit_classifications` in
Supabase. This client only READS those tables to surface non-noise candidates
for a human-in-the-loop engagement workflow (Claude drafts the comment, a
computer-use agent posts it). It also writes a small `reddit_engaged` row so a
candidate is not re-surfaced once acted on.

It does NOT fetch from Reddit directly — keeping all Reddit scraping in the
pipeline (which runs from a residential/CI IP) avoids Cloudflare blocking a
datacenter (Cloud Run) IP.

Connection: defaults to the server's existing Supabase creds, but honors
REDDIT_SUPABASE_URL / REDDIT_SUPABASE_KEY when the Reddit tables live in a
different project.
"""

import os
import re
from datetime import datetime, timedelta, timezone

from supabase import Client, create_client

from mcp_server import config

_client: Client | None = None

# Reddit comment permalinks look like /r/<sub>/comments/<submission>/<slug>/<comment>/
_THREAD_RE = re.compile(r"/comments/([a-z0-9]+)")


def _thread_id(post_id: str, permalink: str = "") -> str:
    """The submission (thread) id a candidate belongs to. A post's id IS the
    thread (t3_<submission>); a comment's thread is parsed from its permalink so
    a post and its comments collapse to the same thread."""
    if post_id.startswith("t3_"):
        return post_id[3:]
    m = _THREAD_RE.search(permalink or "")
    return m.group(1) if m else post_id


def _norm_title(title: str) -> str:
    """Normalized title for crosspost dedup (same content, different subs/ids)."""
    return re.sub(r"\s+", " ", (title or "").strip().lower())

# Higher = surfaced first. 'noise' is filtered out entirely upstream of ranking.
_BUCKET_PRIORITY = {
    "lead_signal": 3,
    "competitor_mention": 2,
    "icp_discussion": 1,
}

# !inner makes the classification join mandatory, so unclassified hits (the bulk
# of reddit_hits) are excluded by the DB — otherwise a recent burst of
# unclassified comment-hits could crowd genuine candidates out of the recency
# window before Python ever filters them.
_HIT_FIELDS = (
    "post_id, subreddit, author, title, body, permalink, source, "
    "created_utc, score, num_comments, matched_keywords, "
    "reddit_classifications!inner(bucket, buyer_persona_hint, company_size_hint, "
    "pain_points, sentiment, mentioned_competitors)"
)


def _get_client() -> Client:
    """Lazy Supabase singleton. Prefers REDDIT_SUPABASE_* overrides, else falls
    back to the server's primary Supabase creds (same project case)."""
    global _client
    if _client is None:
        url = os.getenv("REDDIT_SUPABASE_URL") or config.SUPABASE_URL
        key = os.getenv("REDDIT_SUPABASE_KEY") or config.SUPABASE_SERVICE_ROLE_KEY
        if not url or not key:
            raise RuntimeError(
                "Set SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY (or "
                "REDDIT_SUPABASE_URL + REDDIT_SUPABASE_KEY) to read the "
                "Reddit candidate tables."
            )
        _client = create_client(url, key)
    return _client


def _classification(row: dict) -> dict | None:
    """PostgREST embeds the 1:1 classification as either an object or a 1-element
    list depending on relationship detection. Normalize to a dict (or None)."""
    c = row.get("reddit_classifications")
    if isinstance(c, list):
        c = c[0] if c else None
    return c or None


def _shape(row: dict, now: datetime) -> dict | None:
    """Flatten a hit+classification row into a candidate dict. Returns None for
    noise / unclassified rows (nothing to engage with)."""
    cls = _classification(row)
    if cls is None:
        return None
    bucket = cls.get("bucket")
    if not bucket or bucket == "noise":
        return None

    post_id = row["post_id"]
    kind = "comment" if post_id.startswith("t1_") else "post"
    created = datetime.fromisoformat(row["created_utc"].replace("Z", "+00:00"))
    age_hours = round((now - created).total_seconds() / 3600, 1)

    return {
        "post_id": post_id,
        "kind": kind,
        "subreddit": row.get("subreddit"),
        "author": row.get("author"),
        "title": row.get("title"),
        "body": row.get("body"),
        "permalink": row.get("permalink"),
        "source": row.get("source"),
        "age_hours": age_hours,
        "score": row.get("score"),
        "num_comments": row.get("num_comments"),
        "matched_keywords": row.get("matched_keywords") or [],
        "bucket": bucket,
        "persona": cls.get("buyer_persona_hint"),
        "company_size": cls.get("company_size_hint"),
        "pain_points": cls.get("pain_points") or [],
        "sentiment": cls.get("sentiment"),
        "mentioned_competitors": cls.get("mentioned_competitors") or [],
    }


def _rank(cands: list[dict]) -> list[dict]:
    """Bucket priority first, then most-recent first."""
    return sorted(
        cands,
        key=lambda c: (_BUCKET_PRIORITY.get(c["bucket"], 0), -c["age_hours"]),
        reverse=True,
    )


def _dedup(
    cands: list[dict],
    engaged_ids: set[str],
    engaged_threads: set[str],
    limit: int,
) -> list[dict]:
    """Rank, then keep one highest-ranked candidate per thread and per normalized
    title (crossposts), skipping anything already engaged by id or thread."""
    seen_threads: set[str] = set(engaged_threads)
    seen_titles: set[str] = set()
    out: list[dict] = []
    for c in _rank(cands):
        tid = _thread_id(c["post_id"], c.get("permalink", ""))
        title_key = _norm_title(c.get("title", ""))
        if c["post_id"] in engaged_ids or tid in seen_threads:
            continue
        if title_key and title_key in seen_titles:
            continue
        seen_threads.add(tid)
        if title_key:
            seen_titles.add(title_key)
        out.append(c)
        if len(out) >= limit:
            break
    return out


def get_candidates(
    lookback_hours: int = 48,
    include_posts: bool = True,
    include_comments: bool = True,
    limit: int = 25,
    exclude_engaged: bool = True,
) -> dict:
    """Read recent non-noise candidates (posts and/or in-thread comments) the
    pipeline has already classified, ranked for engagement.

    Pure Supabase read. The caller (Claude) drafts the actual comment; a
    computer-use agent opens each `permalink` in the browser to read live
    context and post.
    """
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=lookback_hours)).isoformat()
    client = _get_client()

    # Non-noise filter is pushed to the DB (inner join + bucket != noise) so
    # recency/limit apply to real candidates, not to the unclassified bulk. Still
    # over-fetch a little, since engaged exclusion happens in Python below.
    rows = (
        client.table("reddit_hits")
        .select(_HIT_FIELDS)
        .gte("created_utc", cutoff)
        .neq("reddit_classifications.bucket", "noise")
        .order("created_utc", desc=True)
        .limit(max(limit * 2, 60))
        .execute()
        .data
    ) or []

    engaged_ids: set[str] = set()
    engaged_threads: set[str] = set()
    if exclude_engaged:
        eng = (
            client.table("reddit_engaged")
            .select("post_id, thread_id")
            .execute()
            .data
        ) or []
        engaged_ids = {e["post_id"] for e in eng}
        engaged_threads = {e["thread_id"] for e in eng if e.get("thread_id")}

    cands: list[dict] = []
    for row in rows:
        shaped = _shape(row, now)
        if shaped is None:
            continue
        if shaped["kind"] == "post" and not include_posts:
            continue
        if shaped["kind"] == "comment" and not include_comments:
            continue
        cands.append(shaped)

    # Dedup, highest-ranked representative wins: skip already-engaged (by id or
    # thread), one per thread (post + its comments collapse), one per normalized
    # title (crossposts to other subs).
    deduped = _dedup(cands, engaged_ids, engaged_threads, limit)

    return {
        "lookback_hours": lookback_hours,
        "generated_at": now.isoformat(),
        "post_count": sum(1 for c in deduped if c["kind"] == "post"),
        "comment_count": sum(1 for c in deduped if c["kind"] == "comment"),
        "candidates": deduped,
    }


def mark_engaged(post_id: str, comment_url: str = "", note: str = "") -> dict:
    """Record that a candidate has been engaged so it stops re-surfacing.
    Idempotent upsert on post_id."""
    client = _get_client()
    thread_id = _thread_id(post_id, comment_url)
    row = {
        "post_id": post_id,
        "thread_id": thread_id,
        "comment_url": comment_url or None,
        "note": note or None,
        "engaged_at": datetime.now(timezone.utc).isoformat(),
    }
    client.table("reddit_engaged").upsert(row, on_conflict="post_id").execute()
    return {"post_id": post_id, "thread_id": thread_id, "engaged": True}
