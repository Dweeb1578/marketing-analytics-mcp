"""Tests for the demo/traffic datapack helpers in composite_tools."""

from mcp_server.clients.ga4 import _url_to_path
from mcp_server.tools.composite_tools import _contact_signals, _discovery_answer


def _sub(field_values):
    return {"form_id": "f", "field_values": field_values}


def test_discovery_answer_matches_underscored_property_name():
    # HubSpot form values are keyed by the internal property name (underscores),
    # not the human label — the matcher must normalise separators.
    subs = [_sub({"how_did_you_hear_about_us": "Google Search"})]
    assert _discovery_answer(subs) == "Google Search"


def test_discovery_answer_matches_label_with_spaces():
    subs = [_sub({"Where did you find us?": "A colleague"})]
    assert _discovery_answer(subs) == "A colleague"


def test_discovery_answer_matches_mixed_case_and_hyphens():
    subs = [_sub({"How-Did-You-Find-Us": "Bing"})]
    assert _discovery_answer(subs) == "Bing"


def test_discovery_answer_ignores_unrelated_fields():
    subs = [_sub({"email": "x@y.com", "company": "Acme"})]
    assert _discovery_answer(subs) == ""


def test_discovery_answer_skips_empty_value():
    subs = [_sub({"how_did_you_hear_about_us": ""})]
    assert _discovery_answer(subs) == ""


def test_discovery_answer_scans_multiple_submissions():
    subs = [
        _sub({"message": "hi"}),
        _sub({"how_did_you_hear_about_us": "ChatGPT"}),
    ]
    assert _discovery_answer(subs) == "ChatGPT"


def test_discovery_answer_handles_missing_field_values():
    assert _discovery_answer([{"form_id": "f"}]) == ""


def test_discovery_answer_prefers_others_overflow_over_bucket():
    # The Ash Wellness case: dropdown = "Others", paired free-text = "Claude".
    # Both field names match the hints; the specific free-text answer must win.
    subs = [_sub({
        "Where did you hear about Acme?": "Others",
        "Where did you hear about Acme? (Others)": "Claude",
    })]
    assert _discovery_answer(subs) == "Claude"


def test_discovery_answer_overflow_wins_regardless_of_field_order():
    subs = [_sub({
        "Where did you hear about Acme? (Others)": "Claude",
        "Where did you hear about Acme?": "Others",
    })]
    assert _discovery_answer(subs) == "Claude"


def test_discovery_answer_falls_back_to_bucket_when_overflow_empty():
    # Dropdown says "Others" but the free-text was left blank — "Others" is all we have.
    subs = [_sub({
        "Where did you hear about Acme?": "Others",
        "Where did you hear about Acme? (Others)": "",
    })]
    assert _discovery_answer(subs) == "Others"


def test_contact_signals_ai_surface_from_discovery_name():
    # Referrer is plain example.com, but the buyer self-reported "Claude" —
    # the self-report alone must set ai_surface_origin (the AEO signal).
    contact = {
        "hs_analytics_first_referrer": "https://www.example.com/",
        "hs_analytics_last_referrer": "https://www.example.com/",
    }
    assert _contact_signals(contact, "Claude")["ai_surface_origin"] == "claude.ai"


def test_contact_signals_ai_surface_referrer_still_wins():
    contact = {"hs_analytics_first_referrer": "https://www.perplexity.ai/search"}
    assert _contact_signals(contact, "")["ai_surface_origin"] == "perplexity.ai"


def test_contact_signals_no_ai_surface_for_ordinary_discovery():
    assert _contact_signals({}, "Google Search")["ai_surface_origin"] == ""


def test_contact_signals_llm_utm_fallback():
    assert _contact_signals({"utm_source": "llm"}, "")["ai_surface_origin"] == "llm"


def test_url_to_path_strips_scheme_and_domain():
    assert _url_to_path("https://www.example.com/feature/billing") == "/feature/billing"


def test_url_to_path_handles_domain_without_scheme():
    # HubSpot's hs_analytics_first_url often comes as "www.example.com/path" (no scheme).
    assert _url_to_path("www.example.com/feature/customer-portal") == "/feature/customer-portal"


def test_url_to_path_passes_through_bare_path():
    assert _url_to_path("/solutions/finance") == "/solutions/finance"


def test_url_to_path_homepage_and_empty():
    assert _url_to_path("www.example.com/") == "/"
    assert _url_to_path("") == "/"
