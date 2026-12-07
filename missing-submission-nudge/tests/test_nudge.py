"""The pure computation of missing-submission-nudge: no core, no clock."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


def member(user_id, role="student", name="Test", surname="User"):
    return {"user_id": user_id, "role": role, "name": name, "surname": surname, "source": "direct"}


# ---- settings -----------------------------------------------------------------------------------------------------


def test_settings_defaults(nudge):
    s = nudge.read_settings({})
    assert (s.enabled, s.hours_before, s.timezone, s.language) == (True, 24, "UTC", "en")


def test_settings_accept_good_values(nudge):
    s = nudge.read_settings({"enabled": False, "hours_before": 6.5, "timezone": "Europe/Kyiv", "language": "uk"})
    assert (s.enabled, s.hours_before, s.timezone, s.language) == (False, 6.5, "Europe/Kyiv", "uk")


@pytest.mark.parametrize("hours", [0, -3, 337, True, "24", None, float("nan")])
def test_settings_ignore_unusable_hours(nudge, hours):
    assert nudge.read_settings({"hours_before": hours}).hours_before == 24


@pytest.mark.parametrize("bounds", [1, 336])
def test_settings_hours_bounds_are_inclusive(nudge, bounds):
    assert nudge.read_settings({"hours_before": bounds}).hours_before == bounds


def test_settings_ignore_unusable_language_and_zone(nudge):
    s = nudge.read_settings({"language": "de", "timezone": "   "})
    assert (s.language, s.timezone) == ("en", "UTC")
    assert nudge.read_settings({"timezone": 5, "language": None}).timezone == "UTC"


# ---- deadlines ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [None, "", "soon", 5, "2026-13-45T00:00:00Z"])
def test_parse_due_rejects_what_is_not_a_time(nudge, text):
    assert nudge.parse_due(text) is None


def test_parse_due_reads_core_forms(nudge):
    assert nudge.parse_due("2026-03-03T09:00:00Z") == datetime(2026, 3, 3, 9, tzinfo=UTC)
    assert nudge.parse_due("2026-03-03T11:00:00.250000+02:00") == datetime(2026, 3, 3, 9, 0, 0, 250000, tzinfo=UTC)
    assert nudge.parse_due("2026-03-03T09:00:00").tzinfo is not None  # naive means UTC


def test_due_soon_window_edges(nudge):
    soon = nudge.is_due_soon
    assert soon(NOW + timedelta(hours=10), NOW, 24)
    assert soon(NOW + timedelta(hours=24), NOW, 24)  # exactly the limit is inside
    assert not soon(NOW + timedelta(hours=24, seconds=1), NOW, 24)
    assert soon(NOW + timedelta(seconds=1), NOW, 24)
    assert not soon(NOW, NOW, 24)  # due right now: closed
    assert not soon(NOW - timedelta(seconds=1), NOW, 24)  # closed
    assert not soon(None, NOW, 24)  # no deadline, nothing to be late for
    assert soon(NOW + timedelta(minutes=89), NOW, 1.5)
    assert not soon(NOW + timedelta(minutes=91), NOW, 1.5)


def test_due_soon_compares_instants_not_offsets(nudge):
    due = datetime(2026, 3, 2, 20, 0, tzinfo=timezone(timedelta(hours=2)))  # 18:00 UTC, six hours ahead
    assert nudge.is_due_soon(due, NOW, 6)
    assert not nudge.is_due_soon(due, NOW, 5.9)


# ---- who is missing -----------------------------------------------------------------------------------------------


def test_missing_students_empty_course(nudge):
    assert nudge.missing_students([], set()) == []
    assert nudge.missing_students([], {"anyone"}) == []


def test_missing_students_one_student(nudge):
    assert [m["user_id"] for m in nudge.missing_students([member("a")], set())] == ["a"]
    assert nudge.missing_students([member("a")], {"a"}) == []


def test_missing_students_skip_staff_and_submitters(nudge):
    roster = [member("t", "teacher"), member("x", "assistant"), member("a"), member("b"), member("c")]
    assert [m["user_id"] for m in nudge.missing_students(roster, {"b"})] == ["a", "c"]


def test_missing_students_ties_and_duplicates_once_in_id_order(nudge):
    roster = [member("c"), member("a"), member("b"), member("a"), member("c")]
    assert [m["user_id"] for m in nudge.missing_students(roster, set())] == ["a", "b", "c"]


def test_missing_students_ignore_submitters_who_left_the_roster(nudge):
    assert [m["user_id"] for m in nudge.missing_students([member("a")], {"ghost"})] == ["a"]


def test_missing_students_ignore_rows_without_a_usable_id(nudge):
    assert nudge.missing_students([{"role": "student"}, {"user_id": None, "role": "student"}, member("a")], set()) \
        == [member("a")]


def test_missing_students_huge_roster(nudge):
    roster = [member(f"{i:06d}") for i in range(50_000)]
    submitted = {f"{i:06d}" for i in range(0, 50_000, 2)}
    found = nudge.missing_students(roster, submitted)
    assert len(found) == 25_000
    assert found[0]["user_id"] == "000001" and found[-1]["user_id"] == "049999"


# ---- keys ---------------------------------------------------------------------------------------------------------


def test_dedupe_key_fits_the_core_and_follows_the_deadline(nudge):
    work = "00000000-0000-4000-8000-000000000001"
    due = datetime(2026, 3, 3, 9, 0, tzinfo=UTC)
    key = nudge.dedupe_key(work, due)
    assert key == f"{work}:20260303T090000Z" and len(key) <= 100
    assert nudge.dedupe_key(work, due + timedelta(hours=1)) != key  # a moved deadline reminds again
    assert nudge.dedupe_key(work, due.astimezone(timezone(timedelta(hours=2)))) == key  # same instant, same key
    assert nudge.dedupe_key("other", due) != key


# ---- the deadline as a person reads it ---------------------------------------------------------------------------


def test_local_deadline_utc_and_zones(nudge):
    due = datetime(2026, 1, 15, 9, 30, tzinfo=UTC)
    assert nudge.local_deadline(due, "UTC") == ("2026-01-15 09:30 (UTC, UTC+00:00)", True)
    assert nudge.local_deadline(due, "Europe/Kyiv") == ("2026-01-15 11:30 (Europe/Kyiv, UTC+02:00)", True)
    assert nudge.local_deadline(due, "Asia/Kolkata")[0] == "2026-01-15 15:00 (Asia/Kolkata, UTC+05:30)"
    assert nudge.local_deadline(due, "America/New_York")[0] == "2026-01-15 04:30 (America/New_York, UTC-05:00)"


def test_local_deadline_around_the_spring_change(nudge):
    # Kyiv jumps from 03:00 to 04:00 on 2026-03-29 at 01:00 UTC.
    before = datetime(2026, 3, 29, 0, 59, tzinfo=UTC)
    after = datetime(2026, 3, 29, 1, 0, tzinfo=UTC)
    assert nudge.local_deadline(before, "Europe/Kyiv")[0] == "2026-03-29 02:59 (Europe/Kyiv, UTC+02:00)"
    assert nudge.local_deadline(after, "Europe/Kyiv")[0] == "2026-03-29 04:00 (Europe/Kyiv, UTC+03:00)"


def test_local_deadline_around_the_autumn_change(nudge):
    # Kyiv goes back from 04:00 to 03:00 on 2026-10-25 at 01:00 UTC: 03:30 happens twice, the offset tells which.
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    second = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    assert nudge.local_deadline(first, "Europe/Kyiv")[0] == "2026-10-25 03:30 (Europe/Kyiv, UTC+03:00)"
    assert nudge.local_deadline(second, "Europe/Kyiv")[0] == "2026-10-25 03:30 (Europe/Kyiv, UTC+02:00)"


def test_local_deadline_crosses_midnight_into_the_next_day(nudge):
    due = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    assert nudge.local_deadline(due, "Europe/Kyiv")[0].startswith("2027-01-01 01:30")


@pytest.mark.parametrize("name", ["Mars/Base", "", "   ", "../etc/passwd", "Europe/Kyiv\x00", "UTC+3", "A" * 500])
def test_local_deadline_unknown_zone_shows_utc(nudge, name):
    text, good = nudge.local_deadline(datetime(2026, 1, 15, 9, 30, tzinfo=UTC), name)
    assert text == "2026-01-15 09:30 (UTC, UTC+00:00)" and good is False


# ---- the words ----------------------------------------------------------------------------------------------------


def test_compose_english(nudge):
    subject, text = nudge.compose("en", "Sam", "Essay 1", "2026-03-03 09:00 (UTC, UTC+00:00)")
    assert subject == "Reminder: Essay 1 is due 2026-03-03 09:00 (UTC, UTC+00:00)"
    assert text.startswith("Hello Sam,\n\n") and "\"Essay 1\"" in text and "2026-03-03 09:00" in text


def test_compose_ukrainian_with_cyrillic_names(nudge):
    subject, text = nudge.compose("uk", "Олена", "Есе «Тарас Шевченко»", "2026-03-03 11:00 (Europe/Kyiv, UTC+02:00)")
    assert "Нагадування" in subject and "Есе «Тарас Шевченко»" in subject
    assert text.startswith("Вітаємо, Олена!") and "Термін здачі: 2026-03-03 11:00" in text


def test_compose_without_a_name_greets_anyone(nudge):
    assert nudge.compose("en", "", "T", "w")[1].startswith("Hello,\n\n")
    assert nudge.compose("uk", "  ", "T", "w")[1].startswith("Вітаємо!\n\n")


def test_compose_unknown_language_is_english(nudge):
    assert nudge.compose("de", "A", "T", "w")[0].startswith("Reminder:")


def test_compose_long_title_keeps_the_subject_within_the_core_limit(nudge):
    subject, text = nudge.compose("uk", "A", "Ж" * 1000, "2026-03-03 11:00 (Europe/Kyiv, UTC+02:00)")
    assert 1 <= len(subject) <= 200 and "…" in subject
    assert "Ж" * 1000 in text  # the body keeps the whole title


def test_compose_strips_control_characters_the_core_would_refuse(nudge):
    subject, text = nudge.compose("en", "Sam\x00\n", "Ti\ntle\x07", "w")
    assert not any(ord(c) < 32 for c in subject)
    assert "\x00" not in text and "\x07" not in text and text.startswith("Hello Sam,")
    assert nudge.compose("en", "A", "\x07\x00", "w")[0] == "Reminder: — is due w"


def test_first_name(nudge):
    assert nudge.first_name({"name": "Іван", "surname": "Петренко"}) == "Іван"
    assert nudge.first_name({"name": None}) == "" and nudge.first_name({}) == ""
