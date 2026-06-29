import json
from datetime import date

import pytest

from mcp_server.tools._shared import err, week_boundaries


def test_week_boundaries_midweek_is_last_completed_mon_sun():
    # 2026-05-30 is a Saturday → last completed week is Mon 18 – Sun 24.
    t_start, t_end, p_start, p_end = week_boundaries("2026-05-30")
    assert (t_start, t_end) == (date(2026, 5, 18), date(2026, 5, 24))
    assert (p_start, p_end) == (date(2026, 5, 11), date(2026, 5, 17))
    assert t_start.weekday() == 0 and t_end.weekday() == 6  # Mon..Sun


def test_week_boundaries_on_monday_excludes_current_week():
    # On Monday 2026-05-25 the current week has not finished → target is the prior week.
    t_start, t_end, _, _ = week_boundaries("2026-05-25")
    assert (t_start, t_end) == (date(2026, 5, 18), date(2026, 5, 24))


def test_week_boundaries_weeks_back_shifts_target():
    t_start, t_end, _, _ = week_boundaries("2026-05-30", weeks_back=2)
    assert (t_start, t_end) == (date(2026, 5, 11), date(2026, 5, 17))


def test_week_boundaries_handles_month_boundary():
    # Monday 2026-03-02 → target week spans Feb into March.
    t_start, t_end, _, _ = week_boundaries("2026-03-02")
    assert (t_start, t_end) == (date(2026, 2, 23), date(2026, 3, 1))


def test_week_boundaries_rejects_zero_weeks_back():
    with pytest.raises(ValueError):
        week_boundaries("2026-05-30", weeks_back=0)


def test_err_includes_is_error_flag():
    result = json.loads(err("my_tool", ValueError("boom")))
    assert result["isError"] is True


def test_err_includes_tool_name():
    result = json.loads(err("my_tool", ValueError("boom")))
    assert result["tool"] == "my_tool"


def test_err_includes_error_message():
    result = json.loads(err("my_tool", ValueError("boom")))
    assert result["error"] == "boom"


from mcp_server.tools._shared import four_week_trend


def test_rising_trend():
    r = four_week_trend([100, 110, 130, 150])
    assert r["direction"] == "up"
    assert r["pct_change"] > 0
    assert r["series"] == [100, 110, 130, 150]


def test_falling_trend():
    r = four_week_trend([150, 130, 110, 90])
    assert r["direction"] == "down"
    assert r["pct_change"] < 0


def test_flat_within_deadband():
    r = four_week_trend([100, 102, 101, 103])
    assert r["direction"] == "flat"


def test_handles_zeros_and_short_input():
    assert four_week_trend([0, 0, 0, 0])["direction"] == "flat"
    assert four_week_trend([10, 20])["direction"] in {"up", "down", "flat"}
    assert four_week_trend([])["direction"] == "flat"


from mcp_server.tools._shared import looks_like_ai_surface


def test_ai_surface_matches_known_assistants():
    for s in ("claude.ai", "perplexity.ai", "chatgpt.com", "gemini.google.com",
              "copilot.microsoft.com", "openai.com", "bard.google.com", "x.ai"):
        assert looks_like_ai_surface(s) is True, s


def test_ai_surface_rejects_ai_inside_words():
    # The reported bug: "ai" inside "mail" / "email" / "retail" must NOT match.
    for s in ("mail.google.com", "email.example.com", "retailer.com",
              "google.com", "linkedin.com", ""):
        assert looks_like_ai_surface(s) is False, s
