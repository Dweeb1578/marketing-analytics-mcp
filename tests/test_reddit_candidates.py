"""Unit tests for the pure shape/rank helpers in clients.reddit.

No live Supabase — these cover the row flattening, noise filtering, post-vs-
comment split, and ranking that decide what gets surfaced.
"""

from datetime import datetime, timezone

from mcp_server.clients import reddit

NOW = datetime(2026, 6, 3, 12, 0, 0, tzinfo=timezone.utc)


def _row(post_id, bucket, created, *, embed_as_list=False):
    cls = {
        "bucket": bucket,
        "buyer_persona_hint": "CFO",
        "company_size_hint": "midmarket",
        "pain_points": ["usage billing"],
        "sentiment": "neg",
        "mentioned_competitors": ["Chargebee"],
    }
    return {
        "post_id": post_id,
        "subreddit": "CFO",
        "author": "someone",
        "title": "t",
        "body": "b",
        "permalink": "https://reddit.com/x",
        "source": "reddit_rss",
        "created_utc": created,
        "score": 1,
        "num_comments": 2,
        "matched_keywords": ["Chargebee"],
        "reddit_classifications": [cls] if embed_as_list else cls,
    }


def test_shape_drops_noise_and_unclassified():
    assert reddit._shape(_row("t3_a", "noise", "2026-06-03T11:00:00+00:00"), NOW) is None
    no_cls = _row("t3_a", "icp_discussion", "2026-06-03T11:00:00+00:00")
    no_cls["reddit_classifications"] = None
    assert reddit._shape(no_cls, NOW) is None


def test_shape_post_vs_comment_and_age():
    post = reddit._shape(_row("t3_a", "lead_signal", "2026-06-03T10:00:00+00:00"), NOW)
    comment = reddit._shape(_row("t1_b", "icp_discussion", "2026-06-03T09:00:00+00:00"), NOW)
    assert post["kind"] == "post" and post["age_hours"] == 2.0
    assert comment["kind"] == "comment" and comment["age_hours"] == 3.0
    assert post["persona"] == "CFO" and post["pain_points"] == ["usage billing"]


def test_shape_handles_embedded_object_or_list():
    obj = reddit._shape(_row("t3_a", "lead_signal", "2026-06-03T11:00:00+00:00", embed_as_list=False), NOW)
    lst = reddit._shape(_row("t3_a", "lead_signal", "2026-06-03T11:00:00+00:00", embed_as_list=True), NOW)
    assert obj["bucket"] == lst["bucket"] == "lead_signal"


def test_rank_bucket_priority_then_recency():
    icp_recent = reddit._shape(_row("t3_a", "icp_discussion", "2026-06-03T11:59:00+00:00"), NOW)
    lead_old = reddit._shape(_row("t3_b", "lead_signal", "2026-06-02T12:00:00+00:00"), NOW)
    comp_mid = reddit._shape(_row("t3_c", "competitor_mention", "2026-06-03T08:00:00+00:00"), NOW)
    ranked = reddit._rank([icp_recent, lead_old, comp_mid])
    assert [c["bucket"] for c in ranked] == [
        "lead_signal", "competitor_mention", "icp_discussion"
    ]


# ── dedup ──────────────────────────────────────────────────────────────

def _cand(post_id, *, thread=None, title="t", bucket="icp_discussion", age=1.0):
    if post_id.startswith("t3_"):
        permalink = f"https://www.reddit.com/r/x/comments/{post_id[3:]}/slug/"
    else:
        permalink = f"https://www.reddit.com/r/x/comments/{thread}/slug/{post_id[3:]}/"
    return {"post_id": post_id, "permalink": permalink, "title": title,
            "bucket": bucket, "age_hours": age}


def test_thread_id_from_post_and_comment():
    assert reddit._thread_id("t3_abc") == "abc"
    assert reddit._thread_id("t1_xyz", "https://www.reddit.com/r/x/comments/sub1/s/xyz/") == "sub1"


def test_norm_title_normalizes():
    assert reddit._norm_title("  Deferred  Revenue  Is HARD ") == "deferred revenue is hard"


def test_dedup_collapses_post_and_its_comments_to_one_thread():
    post = _cand("t3_sub1", title="thread one")
    comment = _cand("t1_c1", thread="sub1", title="thread one (comment)")
    out = reddit._dedup([post, comment], set(), set(), limit=25)
    assert len(out) == 1  # same thread -> one engagement point


def test_dedup_collapses_crossposts_by_title():
    a = _cand("t3_aaa", title="Handling deferred revenue + COGS")
    b = _cand("t3_bbb", title="handling deferred revenue + cogs")  # crosspost, diff id
    out = reddit._dedup([a, b], set(), set(), limit=25)
    assert len(out) == 1


def test_dedup_excludes_engaged_id_and_thread():
    c1 = _cand("t3_sub1", title="a")
    c2 = _cand("t1_c9", thread="sub2", title="b")
    # engaged by exact id (sub1) and by thread (sub2)
    out = reddit._dedup([c1, c2], engaged_ids={"t3_sub1"}, engaged_threads={"sub2"}, limit=25)
    assert out == []


def test_dedup_respects_limit():
    cands = [_cand(f"t3_{i}", title=f"t{i}") for i in range(5)]
    out = reddit._dedup(cands, set(), set(), limit=2)
    assert len(out) == 2
