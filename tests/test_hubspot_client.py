"""Unit tests for hubspot client pure-function helpers.

No HTTP mocking — only pure parser functions are tested here.
"""

from mcp_server.clients.hubspot import _won_stage_ids_from_pipelines


# A realistic slice of Acme's /crm/v3/pipelines/deals response. The lesson it
# encodes: probability == 1.0 is NOT a reliable "won" signal — several non-won
# closed stages (Implementation, Deal Revived, Partner Onboarded) are also
# configured with probability 1.0. Only the stage *labelled* "Closed Won" is a
# genuine sales win.
_ACME_LIKE = {
    "results": [
        {
            "label": "Active Sales Pipeline",
            "stages": [
                {"id": "203265884", "label": "Legal/Paperwork",
                 "metadata": {"probability": "0.8", "isClosed": "false"}},
                {"id": "1193047089", "label": "Soft Closed Won",
                 "metadata": {"probability": "0.9", "isClosed": "false"}},
                {"id": "203403950", "label": "Closed Won",
                 "metadata": {"probability": "1.0", "isClosed": "true"}},
                {"id": "203265885", "label": "Implementation",
                 "metadata": {"probability": "1.0", "isClosed": "true"}},
                {"id": "203285327", "label": "Closed Lost",
                 "metadata": {"probability": "0.0", "isClosed": "true"}},
            ],
        },
        {
            "label": "Nurture Pipeline",
            "stages": [
                {"id": "1370071140", "label": "Deal Revived",
                 "metadata": {"probability": "1.0", "isClosed": "true"}},
                {"id": "1370071141", "label": "Lost",
                 "metadata": {"probability": "0.0", "isClosed": "true"}},
            ],
        },
        {
            "label": "Partnerships Pipeline",
            "stages": [
                {"id": "1203580990", "label": "Partner Onboarded (Won)",
                 "metadata": {"probability": "1.0", "isClosed": "true"}},
            ],
        },
    ]
}


def test_only_closed_won_label_matched_not_probability():
    """The crux: of four probability==1.0 stages, only 'Closed Won' is returned.

    Implementation, Deal Revived, and Partner Onboarded (Won) all carry
    probability 1.0 + isClosed true, but none is a sales win.
    """
    assert _won_stage_ids_from_pipelines(_ACME_LIKE) == ["203403950"]


def test_soft_closed_won_not_matched():
    """'Soft Closed Won' (a pending, not-closed stage) must not be treated as won."""
    payload = {"results": [{"stages": [
        {"id": "soft", "label": "Soft Closed Won",
         "metadata": {"probability": "0.9", "isClosed": "false"}},
    ]}]}
    assert _won_stage_ids_from_pipelines(payload) == []


def test_label_match_is_case_and_whitespace_insensitive():
    """Won detection normalises case and surrounding whitespace."""
    payload = {"results": [{"stages": [
        {"id": "won", "label": "  closed WON ",
         "metadata": {"probability": "1.0", "isClosed": "true"}},
    ]}]}
    assert _won_stage_ids_from_pipelines(payload) == ["won"]


def test_multiple_closed_won_stages_returned_in_order():
    """Every stage labelled 'Closed Won' across pipelines is returned, in order."""
    payload = {"results": [
        {"stages": [
            {"id": "p1-won", "label": "Closed Won",
             "metadata": {"probability": "1.0", "isClosed": "true"}},
            {"id": "p1-impl", "label": "Implementation",
             "metadata": {"probability": "1.0", "isClosed": "true"}},
        ]},
        {"stages": [
            {"id": "p2-won", "label": "Closed Won",
             "metadata": {"probability": "1.0", "isClosed": "true"}},
        ]},
    ]}
    assert _won_stage_ids_from_pipelines(payload) == ["p1-won", "p2-won"]


def test_closed_won_label_but_not_closed_is_excluded():
    """isClosed guard: a non-closed stage labelled 'Closed Won' is excluded."""
    payload = {"results": [{"stages": [
        {"id": "weird", "label": "Closed Won",
         "metadata": {"probability": "1.0", "isClosed": "false"}},
    ]}]}
    assert _won_stage_ids_from_pipelines(payload) == []


def test_missing_label_skipped():
    """A stage with no label is skipped without crashing."""
    payload = {"results": [{"stages": [
        {"id": "no-label", "metadata": {"probability": "1.0", "isClosed": "true"}},
        {"id": "won", "label": "Closed Won",
         "metadata": {"probability": "1.0", "isClosed": "true"}},
    ]}]}
    assert _won_stage_ids_from_pipelines(payload) == ["won"]


def test_missing_metadata_skipped():
    """A stage missing the 'metadata' key is skipped without crashing."""
    payload = {"results": [{"stages": [
        {"id": "no-meta", "label": "Closed Won"},
        {"id": "won", "label": "Closed Won",
         "metadata": {"probability": "1.0", "isClosed": "true"}},
    ]}]}
    assert _won_stage_ids_from_pipelines(payload) == ["won"]


def test_empty_results_returns_empty_list():
    """Empty results list returns an empty list."""
    assert _won_stage_ids_from_pipelines({"results": []}) == []


def test_missing_results_key_returns_empty_list():
    """Payload with no 'results' key returns an empty list."""
    assert _won_stage_ids_from_pipelines({}) == []
