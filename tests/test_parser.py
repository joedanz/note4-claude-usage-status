from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from note4_claude.sample import SAMPLE_NOW, ULTRA_NOW, sample_text, ultra_text
from note4_claude.models import LimitReset, ParseFailed, WindowKind
from note4_claude.parser import parse

NY = ZoneInfo("America/New_York")
NOW = SAMPLE_NOW
FIXTURE = sample_text()


def by_kind(u, kind, label=None):
    return [w for w in u.windows if w.kind == kind and (label is None or w.label == label)][0]


def test_parses_real_modal():
    u = parse(FIXTURE, NOW)
    assert u.plan == "Max (20x)"
    assert u.pace_headline.startswith("Heads up.")
    s = by_kind(u, WindowKind.SESSION_5H)
    w = by_kind(u, WindowKind.WEEK)
    f = by_kind(u, WindowKind.MODEL_WEEK, "Fable")
    assert (s.pct, w.pct, f.pct) == (3, 90, 0)
    assert s.resets_at == datetime(2026, 9, 29, 12, 0, tzinfo=NY)
    assert w.resets_at == datetime(2026, 10, 2, 3, 0, tzinfo=NY)  # Friday
    assert f.resets_at == w.resets_at
    assert s.elapsed_fraction == pytest.approx(0.613, abs=0.01)
    assert w.elapsed_fraction == pytest.approx(0.6135, abs=0.01)


def test_parses_money_and_split():
    u = parse(FIXTURE, NOW)
    assert u.money.usage_credits_usd == 12.40
    assert u.money.cloud_credit_usd == 250.0
    assert u.money.cloud_credit_expires == "2:59 AM EST, November 5"
    assert u.money.month_spend_usd == 21.75
    assert u.money.month_cap_usd == 50.0
    assert u.product_split == {"Claude Code": 100, "Chats": 0, "Cowork": 0, "Other": 0}
    assert u.captured_at == NOW


FABLE_NEW = "Fable\nUp to 50% of your weekly limit\nResets Friday 3:00 AM\n0% used\n"
FABLE_OLD = "Fable this week\nSeparate weekly limit for Fable · Resets Friday 3:00 AM\n0% used\n"


def test_new_model_weekly_is_picked_up_automatically():
    u = parse(FIXTURE.replace(FABLE_NEW, FABLE_NEW.replace("Fable", "Opus")), NOW)
    assert by_kind(u, WindowKind.MODEL_WEEK, "Opus").pct == 0


def test_older_this_week_model_layout_still_parses():
    u = parse(FIXTURE.replace(FABLE_NEW, FABLE_OLD), NOW)
    f = by_kind(u, WindowKind.MODEL_WEEK, "Fable")
    assert (f.pct, f.resets_at) == (0, by_kind(u, WindowKind.WEEK).resets_at)


def test_collapsed_weekly_toggle_just_has_no_model_limit():
    u = parse(FIXTURE.replace(FABLE_NEW, ""), NOW)
    assert [w.kind for w in u.windows] == [WindowKind.SESSION_5H, WindowKind.WEEK]


def test_weekly_limit_wording_in_the_headline_is_not_a_model_limit():
    # The pace headline also says "of your weekly limit"; the plan line above it is not a model.
    text = FIXTURE.replace(
        "Heads up. At this pace you’ll run out tonight, before Friday’s reset.",
        "Fresh week. 3% of your weekly limit used.",
    )
    u = parse(text, NOW)
    assert u.plan == "Max (20x)"
    assert u.pace_headline == "Fresh week. 3% of your weekly limit used."
    assert [w.label for w in u.windows if w.kind == WindowKind.MODEL_WEEK] == ["Fable"]


def test_missing_optional_sections_still_parse():
    head = FIXTURE.split("Cloud session credits")[0]
    u = parse(head, NOW)
    assert u.money.usage_credits_usd is None
    assert u.product_split == {}
    assert by_kind(u, WindowKind.WEEK).pct == 90


def test_missing_required_window_fails():
    text = FIXTURE.replace("This week\nResets Friday 3:00 AM\n90% used\n", "")
    with pytest.raises(ParseFailed):
        parse(text, NOW)


def test_reworded_label_fails_instead_of_guessing():
    with pytest.raises(ParseFailed):
        parse(FIXTURE.replace("This week\nResets", "Your week\nResets"), NOW)


def test_plan_without_a_session_limit_still_parses():
    # Ultra shows no "Current session" at all: only the weekly limit and any model limits.
    session = "Current session\nResets at 12:00 PM\n3% used\n"
    assert session in FIXTURE
    u = parse(FIXTURE.replace(session, "").replace("Max (20x)", "Ultra"), NOW)
    assert u.plan == "Ultra"
    assert [w.kind for w in u.windows] == [WindowKind.WEEK, WindowKind.MODEL_WEEK]


def test_out_of_range_percent_fails():
    with pytest.raises(ParseFailed):
        parse(FIXTURE.replace("90% used", "140% used"), NOW)


def test_reset_beyond_window_length_fails():
    # 5-hour window claiming to reset in 9 hours is not credible
    with pytest.raises(ParseFailed):
        parse(FIXTURE.replace("Resets at 12:00 PM", "Resets at 7:00 PM"), NOW)


def test_no_usage_heading_fails():
    with pytest.raises(ParseFailed):
        parse("Settings\nGeneral\nAccount", NOW)


# Review Focus 1: idle session
def test_idle_session_without_reset_line_is_not_a_failure():
    text = FIXTURE.replace("Current session\nResets at 12:00 PM\n3% used", "Current session\n0% used")
    u = parse(text, NOW)
    s = by_kind(u, WindowKind.SESSION_5H)
    assert s.pct == 0 and s.resets_at is None and s.elapsed_fraction is None


def test_nonzero_session_without_reset_line_fails():
    text = FIXTURE.replace("Current session\nResets at 12:00 PM\n3% used", "Current session\n3% used")
    with pytest.raises(ParseFailed):
        parse(text, NOW)


# Review Focus 5: clock boundaries (session reset moved inside its 5h window for these clocks)
def test_friday_before_reset_resolves_to_same_day():
    text = FIXTURE.replace("Resets at 12:00 PM", "Resets at 5:00 AM")
    now = datetime(2026, 10, 2, 2, 59, tzinfo=NY)  # Friday 2:59 AM
    w = by_kind(parse(text, now), WindowKind.WEEK)
    assert w.resets_at == datetime(2026, 10, 2, 3, 0, tzinfo=NY)


def test_friday_after_reset_resolves_to_next_week():
    text = FIXTURE.replace("Resets at 12:00 PM", "Resets at 5:00 AM")
    now = datetime(2026, 10, 2, 3, 1, tzinfo=NY)
    w = by_kind(parse(text, now), WindowKind.WEEK)
    assert w.resets_at == datetime(2026, 10, 9, 3, 0, tzinfo=NY)


def test_remaining_time_is_real_elapsed_time_across_dst():
    # US clocks fall back at 2:00 AM on Sunday 2026-11-01.
    # Sat 22:00 EDT -> Sun 03:00 EST is 6 real hours, not 5 wall-clock hours.
    text = FIXTURE.replace("Resets Friday 3:00 AM", "Resets Sunday 3:00 AM").replace(
        "Resets at 12:00 PM", "Resets at 1:00 AM"
    )
    now = datetime(2026, 10, 31, 22, 0, tzinfo=NY)
    w = by_kind(parse(text, now), WindowKind.WEEK)
    assert w.elapsed_fraction == pytest.approx(1 - 6 / 168, abs=0.001)


# --- Limit resets (Ultra snapshot) ---------------------------------------------------------------

def weekly_reset(u):
    return next(r for r in u.resets if r.kind == "Weekly")


def test_parses_ultra_snapshot_with_limit_resets():
    u = parse(ultra_text(), ULTRA_NOW)
    assert u.plan == "Ultra"
    assert [(w.kind, w.pct) for w in u.windows] == [(WindowKind.WEEK, 35), (WindowKind.MODEL_WEEK, 4)]
    assert u.resets == (
        LimitReset("Fable", 3, datetime(2027, 3, 9, 2, 59, tzinfo=NY), refills="Fable"),
        LimitReset("Weekly", 1, datetime(2026, 12, 15, 23, 59, tzinfo=NY), refills="Weekly"),
    )


def test_resets_ignore_the_dropdowns_item_lines():
    items = "\n".join(["New model reset · Expires Mar 9, 2027, 2:59 AM EST"] * 3)
    text = ultra_text().replace("Reset for free\nWeekly reset", f"Reset for free\n{items}\nWeekly reset")
    assert parse(text, ULTRA_NOW).resets == parse(ultra_text(), ULTRA_NOW).resets


def test_no_resets_right_now_is_empty():
    assert "No resets right now" in FIXTURE
    assert parse(FIXTURE, NOW).resets == ()


def test_expiry_without_a_year_is_the_next_such_date():
    late_dec = datetime(2026, 12, 20, 9, 0, tzinfo=NY)
    text = ultra_text().replace("Expires Dec 15, 11:59 PM EST", "Expires Jan 3, 11:59 PM EST")
    assert weekly_reset(parse(text, late_dec)).expires_at == datetime(2027, 1, 3, 23, 59, tzinfo=NY)


def test_resets_of_one_type_expiring_on_different_days_give_the_first_expiry():
    text = ultra_text().replace(
        "Weekly reset\nExpires Dec 15, 11:59 PM EST", "Weekly reset · 2\n\nFirst expires Dec 12, 5:00 PM EST"
    )
    assert weekly_reset(parse(text, ULTRA_NOW)) == LimitReset(
        "Weekly", 2, datetime(2026, 12, 12, 17, 0, tzinfo=NY), refills="Weekly"
    )


def test_unfamiliar_expiry_wording_still_finds_the_date():
    text = ultra_text().replace("Expires Dec 15", "Use by Dec 15")
    assert weekly_reset(parse(text, ULTRA_NOW)).expires_at == datetime(2026, 12, 15, 23, 59, tzinfo=NY)


def test_unreadable_expiry_keeps_the_reset_without_a_date():
    text = ultra_text().replace("Expires Dec 15, 11:59 PM EST", "Expires soon")
    assert weekly_reset(parse(text, ULTRA_NOW)) == LimitReset("Weekly", 1, None, refills="Weekly")


def test_a_changed_resets_section_never_fails_the_read():
    text = ultra_text().replace("Fable reset · 3", "Fable reset · three").replace("Weekly reset", "Weekly refill")
    u = parse(text, ULTRA_NOW)
    assert u.resets == ()
    assert [w.pct for w in u.windows] == [35, 4]


# --- Sections that reuse a window heading but are not limits --------------------------------------

# Seen 2026-12-01: a promotional credit with its own "This week" heading and a dollar balance, not "% used".
DUET_CREDIT = (
    "Claude Duet credit\nThis week\n\nResets Fri 2:00 AM\n$212.40 left of $300\n"
    "$300 in promotional credit each week. Unused credit expires each week. Terms apply\n"
)


def test_a_credit_section_under_a_this_week_heading_is_not_a_limit():
    text = ultra_text().replace("Usage credits\n", DUET_CREDIT + "Usage credits\n", 1)
    assert DUET_CREDIT in text
    u = parse(text, ULTRA_NOW)
    assert [(w.kind, w.pct) for w in u.windows] == [(WindowKind.WEEK, 35), (WindowKind.MODEL_WEEK, 4)]
    assert u.resets == parse(ultra_text(), ULTRA_NOW).resets
    assert u.money == parse(ultra_text(), ULTRA_NOW).money


def test_a_model_limit_without_a_percent_drops_only_that_limit():
    pct_line = "\n4% used\n"
    assert ultra_text().count(pct_line) == 1
    u = parse(ultra_text().replace(pct_line, "\nNot started\n"), ULTRA_NOW)
    assert [(w.kind, w.pct) for w in u.windows] == [(WindowKind.WEEK, 35)]


def test_expiry_with_non_breaking_spaces_still_finds_the_date():
    # The live page spaces its dates with U+00A0: "Expires Dec\xa015, 11:59\xa0PM\xa0EST".
    text = ultra_text().replace("Expires Dec 15, 11:59 PM EST", "Expires Dec\xa015, 11:59\xa0PM\xa0EST")
    assert weekly_reset(parse(text, ULTRA_NOW)).expires_at == datetime(2026, 12, 15, 23, 59, tzinfo=NY)
