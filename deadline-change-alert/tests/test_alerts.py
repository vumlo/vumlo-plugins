"""The pure part: what is a change, what does a notice say. No FakeCore, no state, no clock."""

import pytest

KYIV_WINTER = "2026-03-06T21:59:00Z"  # 23:59 in Kyiv (UTC+2)
KYIV_SUMMER = "2026-07-06T20:59:00Z"  # 23:59 in Kyiv (UTC+3)


def settings(alerts, zone="Europe/Kyiv", language="en", enabled=True):
    return alerts.read_settings({"timezone": zone, "language": language, "enabled": enabled})


# ---- due_iso ------------------------------------------------------------------------------------------------------


def test_due_iso_makes_one_spelling_of_an_instant(alerts):
    a = alerts.due_iso({"due_at": "2026-03-06T23:59:00+02:00"})
    b = alerts.due_iso({"due_at": "2026-03-06T21:59:00Z"})
    c = alerts.due_iso({"due_at": "2026-03-06T21:59:00.000000Z"})
    assert a == b == c == KYIV_WINTER


@pytest.mark.parametrize("assignment", [{}, {"due_at": None}])
def test_no_deadline_is_none(alerts, assignment):
    assert alerts.due_iso(assignment) is None


@pytest.mark.parametrize("value", ["tomorrow", "", 5, ["x"], "2026-13-45T00:00:00Z"])
def test_a_deadline_that_is_not_a_time_is_refused(alerts, value):
    with pytest.raises(ValueError):
        alerts.due_iso({"due_at": value})


# ---- decide -------------------------------------------------------------------------------------------------------


def test_an_unknown_assignment_in_a_sweep_is_only_remembered(alerts):
    remembered, change = alerts.decide(None, KYIV_WINTER, announced=False)
    assert remembered == {"due_at": KYIV_WINTER, "rev": 0} and change is None


def test_an_unknown_assignment_in_an_event_is_a_change_from_unknown(alerts):
    remembered, change = alerts.decide(None, KYIV_WINTER, announced=True)
    assert remembered["due_at"] == KYIV_WINTER
    assert change == (alerts.UNKNOWN, KYIV_WINTER)


def test_the_same_deadline_is_no_change_and_keeps_the_memory(alerts):
    cached = {"due_at": KYIV_WINTER, "rev": 3}
    assert alerts.decide(cached, KYIV_WINTER, announced=True) == (cached, None)


def test_a_moved_deadline_counts_a_revision(alerts):
    remembered, change = alerts.decide({"due_at": KYIV_WINTER, "rev": 3}, KYIV_SUMMER, announced=False)
    assert remembered == {"due_at": KYIV_SUMMER, "rev": 4}
    assert change == (KYIV_WINTER, KYIV_SUMMER)


def test_set_and_cleared_are_changes(alerts):
    assert alerts.decide({"due_at": None, "rev": 0}, KYIV_WINTER, announced=False)[1] == (None, KYIV_WINTER)
    assert alerts.decide({"due_at": KYIV_WINTER, "rev": 0}, None, announced=False)[1] == (KYIV_WINTER, None)


def test_a_memory_without_a_revision_still_works(alerts):
    assert alerts.decide({"due_at": None}, KYIV_WINTER, announced=False)[0]["rev"] == 1


# ---- merge_pending ------------------------------------------------------------------------------------------------


def test_a_new_notice_is_just_that_change(alerts):
    notice = alerts.merge_pending(None, KYIV_WINTER, KYIV_SUMMER, 1, 100, "c", "T")
    assert notice == {"old": KYIV_WINTER, "new": KYIV_SUMMER, "rev": 1, "since": 100, "course_id": "c", "title": "T"}


def test_two_changes_before_delivery_become_one_from_the_first_old_to_the_last_new(alerts):
    first = alerts.merge_pending(None, KYIV_WINTER, KYIV_SUMMER, 1, 100, "c", "T")
    merged = alerts.merge_pending(first, KYIV_SUMMER, None, 2, 900, "c", "Renamed")
    assert (merged["old"], merged["new"], merged["rev"], merged["since"], merged["title"]) == \
        (KYIV_WINTER, None, 2, 100, "Renamed")


def test_a_deadline_that_went_back_leaves_nothing_to_say(alerts):
    first = alerts.merge_pending(None, KYIV_WINTER, KYIV_SUMMER, 1, 100, "c", "T")
    assert alerts.merge_pending(first, KYIV_SUMMER, KYIV_WINTER, 2, 200, "c", "T") is None


def test_unknown_stays_unknown_when_merged(alerts):
    first = alerts.merge_pending(None, alerts.UNKNOWN, KYIV_WINTER, 0, 1, "c", "T")
    assert alerts.merge_pending(first, KYIV_WINTER, KYIV_SUMMER, 1, 2, "c", "T")["old"] == alerts.UNKNOWN


# ---- visible ------------------------------------------------------------------------------------------------------


def test_seconds_do_not_make_a_visible_change(alerts):
    assert not alerts.visible("2026-03-06T21:59:00Z", "2026-03-06T21:59:40Z")
    assert alerts.visible("2026-03-06T21:59:00Z", "2026-03-06T22:00:00Z")


def test_set_cleared_and_unknown_are_always_visible(alerts):
    assert alerts.visible(None, KYIV_WINTER) and alerts.visible(KYIV_WINTER, None)
    assert alerts.visible(alerts.UNKNOWN, KYIV_WINTER)


def test_the_same_wall_clock_time_an_hour_apart_is_visible(alerts):
    # Kyiv, 25 Oct 2026: 03:30 happens twice (EEST then EET)
    assert alerts.visible("2026-10-25T00:30:00Z", "2026-10-25T01:30:00Z")


# ---- dedupe_key ---------------------------------------------------------------------------------------------------


def test_the_key_names_the_change_and_stays_short(alerts):
    aid = "00000000-0000-4000-8000-000000000042"
    one = alerts.dedupe_key(aid, {"rev": 1, "new": KYIV_WINTER})
    assert one == alerts.dedupe_key(aid, {"rev": 1, "new": KYIV_WINTER})
    assert one != alerts.dedupe_key(aid, {"rev": 2, "new": KYIV_WINTER})
    assert one != alerts.dedupe_key(aid, {"rev": 1, "new": KYIV_SUMMER})
    assert alerts.dedupe_key(aid, {"rev": 99999, "new": None}).endswith(":none")
    assert len(one) <= 100


# ---- settings and zones -------------------------------------------------------------------------------------------


def test_settings_defaults_and_fallbacks(alerts):
    s = alerts.read_settings({})
    assert (s.enabled, s.zone_name, s.language) == (True, "UTC", "en")
    assert alerts.read_settings({"enabled": False}).enabled is False
    assert alerts.read_settings({"language": "de"}).language == "en"
    assert alerts.read_settings({"language": "both"}).language == "both"


@pytest.mark.parametrize("name", ["Mars/Base", "", "   ", None, 5, "../etc/passwd", "/etc/passwd", "Europe", "a\x00b"])
def test_a_bad_timezone_falls_back_to_utc(alerts, name):
    assert alerts.read_settings({"timezone": name}).zone_name == "UTC"


def test_a_good_timezone_is_kept(alerts):
    s = alerts.read_settings({"timezone": " Europe/Kyiv "})
    assert s.zone_name == "Europe/Kyiv"


# ---- when / offset (timezone and DST) -----------------------------------------------------------------------------


def test_when_in_english_and_ukrainian_with_the_offset_of_that_day(alerts):
    s = settings(alerts)
    assert alerts.when(KYIV_WINTER, s.zone, s.zone_name, "en") == "Friday, 6 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)"
    assert alerts.when(KYIV_SUMMER, s.zone, s.zone_name, "en") == "Monday, 6 July 2026, 23:59 (Europe/Kyiv, UTC+03:00)"
    assert alerts.when(KYIV_WINTER, s.zone, s.zone_name, "uk") == "пʼятниця, 6 березня 2026, 23:59 (Europe/Kyiv, UTC+02:00)"


def test_when_across_the_spring_clock_change(alerts):
    s = settings(alerts)
    # Kyiv, 29 Mar 2026: 03:00 EET jumps to 04:00 EEST
    assert "01:59 (Europe/Kyiv, UTC+02:00)" in alerts.when("2026-03-28T23:59:00Z", s.zone, s.zone_name, "en")
    assert "04:00 (Europe/Kyiv, UTC+03:00)" in alerts.when("2026-03-29T01:00:00Z", s.zone, s.zone_name, "en")


def test_when_on_the_night_the_clocks_go_back_tells_the_two_03_30_apart(alerts):
    s = settings(alerts)
    first = alerts.when("2026-10-25T00:30:00Z", s.zone, s.zone_name, "en")
    second = alerts.when("2026-10-25T01:30:00Z", s.zone, s.zone_name, "en")
    assert "03:30 (Europe/Kyiv, UTC+03:00)" in first and "03:30 (Europe/Kyiv, UTC+02:00)" in second


def test_when_crosses_midnight_into_another_day_and_year(alerts):
    s = settings(alerts, "Pacific/Auckland")
    assert alerts.when("2026-12-31T11:30:00Z", s.zone, s.zone_name, "en").startswith("Friday, 1 January 2027, 00:30")
    assert "UTC+13:00" in alerts.when("2026-12-31T11:30:00Z", s.zone, s.zone_name, "en")


@pytest.mark.parametrize("zone,offset", [("Asia/Kolkata", "UTC+05:30"), ("America/St_Johns", "UTC-03:30"),
                                         ("America/New_York", "UTC-05:00"), ("UTC", "UTC+00:00")])
def test_offsets_with_halves_and_negatives(alerts, zone, offset):
    s = settings(alerts, zone)
    assert offset in alerts.when("2026-01-15T12:00:00Z", s.zone, s.zone_name, "en")


# ---- compose ------------------------------------------------------------------------------------------------------


def notice(old, new, title="Essay 1"):
    return {"old": old, "new": new, "rev": 1, "since": 0, "course_id": "c", "title": title}


def test_moved_deadline_says_was_and_now(alerts):
    subject, text = alerts.compose(notice(KYIV_WINTER, KYIV_SUMMER), settings(alerts))
    assert subject == "Deadline changed: Essay 1"
    assert 'The deadline for "Essay 1" has changed.' in text
    assert "Was: Friday, 6 March 2026, 23:59 (Europe/Kyiv, UTC+02:00)" in text
    assert "Now: Monday, 6 July 2026, 23:59 (Europe/Kyiv, UTC+03:00)" in text


def test_set_deadline(alerts):
    _, text = alerts.compose(notice(None, KYIV_WINTER), settings(alerts))
    assert "A deadline was set" in text and "New deadline: Friday, 6 March" in text and "Was" not in text


def test_removed_deadline(alerts):
    _, text = alerts.compose(notice(KYIV_WINTER, None), settings(alerts))
    assert "was removed" in text and "Was: Friday" in text and "Now: no deadline" in text


def test_unknown_old_deadline_names_only_the_new_one(alerts):
    _, text = alerts.compose(notice(alerts.UNKNOWN, KYIV_WINTER), settings(alerts))
    assert "New deadline: Friday, 6 March" in text and "Was" not in text and "unknown" not in text
    _, gone = alerts.compose(notice(alerts.UNKNOWN, None), settings(alerts))
    assert "was removed" in gone and "Now" not in gone


def test_ukrainian_and_both(alerts):
    subject, text = alerts.compose(notice(KYIV_WINTER, KYIV_SUMMER, "Есе №1"), settings(alerts, language="uk"))
    assert subject == "Змінено термін здачі: Есе №1"
    assert "Було: пʼятниця, 6 березня 2026" in text and "Стало: понеділок, 6 липня 2026" in text
    subject, text = alerts.compose(notice(KYIV_WINTER, KYIV_SUMMER, "Есе №1"), settings(alerts, language="both"))
    assert subject == "Deadline changed: Есе №1 / Змінено термін здачі: Есе №1"
    assert text.index("Was:") < text.index("---") < text.index("Було:")


def test_titles_are_cleaned_and_cut(alerts):
    assert alerts.clean_title("  a\x00b\n\tc‮d  ") == "a b c d"
    assert alerts.clean_title(None) == "-" and alerts.clean_title("   ") == "-"
    long = alerts.clean_title("Я" * 500)
    assert len(long) == alerts.MAX_TITLE and long.endswith("…")


def test_the_subject_fits_the_core_limit_even_in_both_languages(alerts):
    subject, _ = alerts.compose(notice(KYIV_WINTER, None, "Ж" * 500), settings(alerts, language="both"))
    assert 1 <= len(subject) <= 200


def test_braces_in_a_title_are_not_a_template(alerts):
    subject, text = alerts.compose(notice(KYIV_WINTER, None, "{title} {0} %s"), settings(alerts))
    assert "{title} {0} %s" in subject and "{title} {0} %s" in text
