"""Reddit engagement-queue tools (Supabase-backed, read + light writeback).

reddit_engagement_candidates — surface recent non-noise posts & in-thread
    comments the pipeline already classified, ranked for a human-in-the-loop
    commenting workflow. Claude drafts the comment; a computer-use agent opens
    the permalink to read live context and post.
reddit_mark_engaged — record that a candidate was acted on so it stops
    re-surfacing.

These tools never fetch from Reddit directly — all scraping stays in the
pipeline (residential/CI IP) to avoid Cloudflare blocking the Cloud Run IP.
"""

from mcp_server.tools._shared import err, ok


def register(mcp) -> None:
    @mcp.tool()
    def reddit_engagement_candidates(
        lookback_hours: int = 48,
        include_posts: bool = True,
        include_comments: bool = True,
        limit: int = 25,
        exclude_engaged: bool = True,
    ) -> str:
        """Return recent, classified, non-noise Reddit candidates to comment on.

        Reads the monitor pipeline's `reddit_hits` + `reddit_classifications`
        tables (no live Reddit fetch). Candidates are ranked by bucket priority
        (lead_signal > competitor_mention > icp_discussion) then recency, and
        split into posts vs in-thread comments. Each candidate includes the
        permalink, subreddit, title/body, author, age, and classification
        context (bucket, persona, pain_points, sentiment, mentioned competitors).

        Intended use: draft a genuinely helpful, native-voice comment for the
        ones worth engaging (open the permalink first to read existing replies so
        you don't repeat them), then call reddit_mark_engaged after posting.

        Args:
            lookback_hours: Only candidates created within this window. Default 48.
            include_posts: Include top-level post candidates. Default true.
            include_comments: Include in-thread comment candidates (reply
                opportunities). Default true.
            limit: Max candidates returned after ranking. Default 25.
            exclude_engaged: Hide candidates already recorded via
                reddit_mark_engaged. Default true.
        """
        try:
            from mcp_server.clients import reddit

            return ok(reddit.get_candidates(
                lookback_hours=lookback_hours,
                include_posts=include_posts,
                include_comments=include_comments,
                limit=limit,
                exclude_engaged=exclude_engaged,
            ))
        except Exception as ex:
            return err("reddit_engagement_candidates", ex)

    @mcp.tool()
    def reddit_mark_engaged(
        post_id: str, comment_url: str = "", note: str = ""
    ) -> str:
        """Record that a Reddit candidate was engaged so it stops re-surfacing.

        Idempotent upsert on post_id — call it once a comment is actually posted.

        Args:
            post_id: The candidate's post_id (e.g. "t3_abc123" for a post or
                "t1_def456" for an in-thread comment), exactly as returned by
                reddit_engagement_candidates.
            comment_url: Permalink of the comment that was posted (optional, for
                the audit trail).
            note: Free-text note, e.g. "skipped — off-topic" or "posted" (optional).
        """
        try:
            from mcp_server.clients import reddit

            return ok(reddit.mark_engaged(post_id, comment_url, note))
        except Exception as ex:
            return err("reddit_mark_engaged", ex)
