"""The computation alone: no core, no clock but the arguments."""

import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from vumlo_plugins import clock

NOW = datetime(2026, 3, 2, 8, 0, tzinfo=UTC)
UTC_ZONE = ZoneInfo("UTC")


def iso(days: float, base: datetime = NOW) -> str:
    return clock.iso(base - timedelta(days=days))


def row(student: str, days: float, graded_days: float | None = None, attempt: int = 1, **extra):
    return {"id": f"s-{student}-{attempt}", "student_id": student, "attempt": attempt, "submitted_at": iso(days),
            "is_late": False, "graded_at": None if graded_days is None else iso(graded_days), **extra}


# ---- scan ----------------------------------------------------------------------------------------------------------


def test_empty_course_has_nothing_waiting(mod):
    result = mod.sla.scan([], NOW, 3)
    assert result.waiting == [] and result.invalid == 0 and result.oldest is None


def test_one_student_waiting_since_the_submission(mod):
    result = mod.sla.scan([row("a", 5)], NOW, 3)
    assert [(w.student_id, w.attempts) for w in result.waiting] == [("a", 1)]
    assert result.oldest == NOW - timedelta(days=5)


def test_exactly_at_the_limit_waits_and_a_second_short_of_it_does_not(mod):
    at = {"student_id": "a", "submitted_at": clock.iso(NOW - timedelta(days=3)), "graded_at": None}
    short = {"student_id": "b", "submitted_at": clock.iso(NOW - timedelta(days=3) + timedelta(seconds=1)),
             "graded_at": None}
    assert [w.student_id for w in mod.sla.scan([at, short], NOW, 3).waiting] == ["a"]


def test_a_graded_submission_is_not_waiting(mod):
    assert mod.sla.scan([row("a", 10, graded_days=2)], NOW, 3).waiting == []


def test_resubmission_after_the_grade_waits_from_the_resubmission(mod):
    rows = [row("a", 20, graded_days=15, attempt=1), row("a", 6, graded_days=15, attempt=2)]
    waiting = mod.sla.scan(rows, NOW, 3).waiting
    assert [(w.student_id, w.attempts, w.since) for w in waiting] == [("a", 1, NOW - timedelta(days=6))]


def test_resubmission_after_the_grade_that_is_still_young_does_not_wait(mod):
    rows = [row("a", 20, graded_days=15, attempt=1), row("a", 1, graded_days=15, attempt=2)]
    assert mod.sla.scan(rows, NOW, 3).waiting == []


def test_two_ungraded_attempts_wait_from_the_first_and_count_two(mod):
    waiting = mod.sla.scan([row("a", 9, attempt=1), row("a", 4, attempt=2)], NOW, 3).waiting
    assert [(w.attempts, w.since) for w in waiting] == [(2, NOW - timedelta(days=9))]


def test_a_grade_published_at_the_moment_of_submission_counts_as_graded(mod):
    same = {"student_id": "a", "submitted_at": iso(5), "graded_at": iso(5)}
    assert mod.sla.scan([same], NOW, 3).waiting == []


def test_ties_are_ordered_by_student_id_and_the_oldest_comes_first(mod):
    rows = [row("c", 5), row("a", 5), row("b", 9), row("d", 4)]
    assert [w.student_id for w in mod.sla.scan(rows, NOW, 3).waiting] == ["b", "a", "c", "d"]


def test_fractional_limit(mod):
    assert [w.student_id for w in mod.sla.scan([row("a", 1), row("b", 0.4)], NOW, 0.5).waiting] == ["a"]


def test_a_submission_from_the_future_has_not_waited(mod):
    assert mod.sla.scan([row("a", -1)], NOW, 3).waiting == []


def test_times_with_offsets_and_microseconds_are_read(mod):
    rows = [{"student_id": "a", "submitted_at": "2026-02-20T10:00:00.123456+02:00", "graded_at": None}]
    assert len(mod.sla.scan(rows, NOW, 3).waiting) == 1


@pytest.mark.parametrize("bad", [
    {"student_id": "a", "submitted_at": None},
    {"student_id": "a", "submitted_at": "yesterday"},
    {"student_id": "a", "submitted_at": 12345},
    {"student_id": "", "submitted_at": "2026-02-01T00:00:00Z"},
    {"student_id": None, "submitted_at": "2026-02-01T00:00:00Z"},
    {"student_id": 7, "submitted_at": "2026-02-01T00:00:00Z"},
    {"student_id": "a", "submitted_at": "2026-02-01T00:00:00Z", "graded_at": "soon"},
    {"submitted_at": "2026-02-01T00:00:00Z"},
    "not a row", None, 3,
])
def test_unusable_rows_are_counted_and_left_out(mod, bad):
    result = mod.sla.scan([bad, row("ok", 5)], NOW, 3)
    assert [w.student_id for w in result.waiting] == ["ok"] and result.invalid == 1


def test_an_unusable_grade_date_does_not_make_the_student_look_waiting(mod):
    """The row is dropped, not guessed at: the other attempts of that student are still judged by their own data."""
    rows = [row("a", 9, graded_days=8), {"student_id": "a", "submitted_at": iso(7), "graded_at": "x"}]
    result = mod.sla.scan(rows, NOW, 3)
    assert result.waiting == [] and result.invalid == 1


def test_students_off_the_roster_are_left_out_only_when_a_roster_is_known(mod):
    rows = [row("here", 5), row("gone", 5)]
    known = mod.sla.scan(rows, NOW, 3, {"here"})
    assert [w.student_id for w in known.waiting] == ["here"] and known.outside == 1
    assert len(mod.sla.scan(rows, NOW, 3, None).waiting) == 2


def test_a_hundred_thousand_rows_are_fast_and_right(mod):
    rows = [row(f"s{i % 20000}", 5 + (i % 7)) for i in range(100_000)]
    started = time.perf_counter()
    result = mod.sla.scan(rows, NOW, 3)
    assert time.perf_counter() - started < 5
    assert len(result.waiting) == 20000
    assert result.waiting[0].since <= result.waiting[-1].since


# ---- time ----------------------------------------------------------------------------------------------------------


def test_age_is_whole_days_of_elapsed_time(mod):
    assert mod.sla.age_days(NOW - timedelta(days=2, hours=23), NOW) == 2
    assert mod.sla.age_days(NOW - timedelta(days=3), NOW) == 3
    assert mod.sla.age_days(NOW + timedelta(days=1), NOW) == 0


def test_a_daylight_saving_change_does_not_add_a_day_to_the_wait(mod):
    """Kyiv local midnight on 29 March 2026 to local midnight on 1 April is three calendar days but 71 hours."""
    kyiv = ZoneInfo("Europe/Kyiv")
    start = datetime(2026, 3, 29, 0, 0, tzinfo=kyiv)
    end = datetime(2026, 4, 1, 0, 0, tzinfo=kyiv)
    assert (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() == 71 * 3600
    assert mod.sla.age_days(start.astimezone(UTC), end.astimezone(UTC)) == 2
    rows = [{"student_id": "a", "submitted_at": clock.iso(start), "graded_at": None}]
    assert mod.sla.scan(rows, end.astimezone(UTC), 3).waiting == []
    assert len(mod.sla.scan(rows, end.astimezone(UTC) + timedelta(hours=1), 3).waiting) == 1


@pytest.mark.parametrize("value,expected", [
    (3, 3.0), (0.5, 0.5), (60, 60.0), (0, 3.0), (-2, 3.0), (True, 3.0), ("5", 3.0), (None, 3.0),
    (float("nan"), 3.0), (float("inf"), 3.0),
])
def test_threshold_days_falls_back_to_the_default(mod, value, expected):
    assert mod.sla.threshold_days(value) == expected


def test_level(mod):
    assert mod.sla.level(None, 3) == "ok"
    assert mod.sla.level(3, 3) == "warn"
    assert mod.sla.level(5, 3) == "warn"
    assert mod.sla.level(6, 3) == "alert"


def test_span_and_plural(mod):
    assert [mod.sla.span(d) for d in (1, 3, 1.5)] == ["1 day", "3 days", "1.5 days"]
    assert [mod.sla.plural(n, "student") for n in (0, 1, 2)] == ["0 students", "1 student", "2 students"]


# ---- the report ----------------------------------------------------------------------------------------------------


def names(student_id):
    return {"a": "Олена К.", "b": "Іван М."}.get(student_id, f"Student {student_id[-4:]}")


def test_report_for_students_waiting(mod):
    result = mod.sla.scan([row("a", 8), row("b", 4, attempt=1)], NOW, 3)
    report = mod.sla.assignment_report(result, 3, NOW, UTC_ZONE, names)
    display = report.data["display"]
    assert display["level"] == "alert" and display["title"] == "Waiting for a grade"
    assert display["table"]["columns"] == ["Student", "Submitted", "Waiting (days)", "Attempts"]
    assert display["table"]["rows"] == [["Олена К.", "2026-02-22", 8, 1], ["Іван М.", "2026-02-26", 4, 1]]
    assert {"label": "Oldest (days)", "value": "8"} in display["facts"]
    assert report.summary == "2 waiting 3 days or more; the oldest 8 days."
    assert report.data["waiting"] == 2 and report.data["oldest_days"] == 8 and report.data["limit_days"] == 3


def test_report_when_nothing_waits_is_ok_and_has_no_rows(mod):
    report = mod.sla.assignment_report(mod.sla.scan([], NOW, 3), 3, NOW, UTC_ZONE, names)
    assert report.data["display"]["level"] == "ok" and report.data["display"]["table"]["rows"] == []
    assert report.summary == "No submission has waited 3 days for a grade."


def test_report_shows_the_date_in_the_plugin_timezone(mod):
    late = {"student_id": "a", "submitted_at": "2026-02-20T23:30:00Z", "graded_at": None}
    result = mod.sla.scan([late], NOW, 3)
    kyiv = mod.sla.assignment_report(result, 3, NOW, ZoneInfo("Europe/Kyiv"), names)
    utc = mod.sla.assignment_report(result, 3, NOW, UTC_ZONE, names)
    assert kyiv.data["display"]["table"]["rows"][0][1] == "2026-02-21"
    assert utc.data["display"]["table"]["rows"][0][1] == "2026-02-20"


def test_report_for_a_huge_list_is_cut_to_the_table_limit_and_says_so(mod):
    result = mod.sla.scan([row(f"s{i:05d}", 5 + i / 100000) for i in range(5000)], NOW, 3)
    report = mod.sla.assignment_report(result, 3, NOW, UTC_ZONE, names)
    table = report.data["display"]["table"]
    assert len(table["rows"]) <= 200
    assert {"label": "More rows", "value": str(5000 - len(table["rows"]))} in report.data["display"]["facts"]
    assert report.summary.startswith("5000 waiting")
    assert len(report.summary.encode()) <= 500


def test_report_mentions_rows_left_out(mod):
    result = mod.sla.scan([row("a", 8), {"student_id": "x"}, row("gone", 8)], NOW, 3, {"a"})
    facts = {f["label"]: f["value"] for f in mod.sla.assignment_report(result, 3, NOW, UTC_ZONE, names).data["display"]["facts"]}
    assert facts["Rows left out (unusable)"] == "1" and facts["Rows left out (not on the roster)"] == "1"


# ---- the digest ----------------------------------------------------------------------------------------------------


def test_digest_lists_assignments_oldest_first_with_counts_only(mod):
    Line = mod.sla.Line
    subject, text = mod.sla.digest([Line("Quiz 2", 1, 4), Line("Курсова робота", 12, 9)], 3)
    assert subject == "Ungraded work: 13 waiting 3 days or more"
    lines = text.splitlines()
    assert lines[0] == "13 student submissions have waited 3 days or more for a grade, across 2 assignments."
    assert lines[2] == "- Курсова робота: 12 waiting, the oldest 9 days"
    assert lines[3] == "- Quiz 2: 1 waiting, the oldest 4 days"


def test_digest_singular(mod):
    subject, text = mod.sla.digest([mod.sla.Line("Essay", 1, 1)], 1)
    assert subject == "Ungraded work: 1 waiting 1 day or more"
    assert text.startswith("1 student submission has waited 1 day or more for a grade, across 1 assignment.")
    assert "the oldest 1 day" in text and "1 days" not in text


def test_digest_with_thousands_of_assignments_stays_short(mod):
    lines = [mod.sla.Line(f"Assignment {i}", 1, i % 30) for i in range(10_000)]
    subject, text = mod.sla.digest(lines, 3)
    assert len(text) < 5000 and "... and 9970 more assignments." in text
    assert len(subject) <= 200 and subject.startswith("Ungraded work: 10000 waiting")


def test_digest_titles_are_one_clean_line(mod):
    _, text = mod.sla.digest([mod.sla.Line("Bad\nTitle\x00 " + "я" * 200, 1, 5)], 3)
    entry = [l for l in text.splitlines() if l.startswith("- ")]
    assert len(entry) == 1 and "\x00" not in entry[0] and "Bad Title" in entry[0]
    assert all(ord(c) >= 32 or c == "\n" for c in text)


# ---- names ---------------------------------------------------------------------------------------------------------


def test_names_are_a_first_name_and_an_initial(mod):
    members = [{"user_id": "u1", "name": "Олена", "surname": "ковальчук"}, {"user_id": "u2", "name": "Madonna", "surname": ""}]
    name = mod.sla.name_lookup(members)
    assert name("u1") == "Олена К." and name("u2") == "Madonna"


def test_two_people_with_one_short_name_get_the_end_of_their_id(mod):
    members = [{"user_id": "u-1111", "name": "Іван", "surname": "Мельник"},
               {"user_id": "u-2222", "name": "Іван", "surname": "Мороз"}]
    name = mod.sla.name_lookup(members)
    assert name("u-1111") == "Іван М. [1111]" and name("u-2222") == "Іван М. [2222]"


def test_a_person_without_a_name_is_an_anonymous_student(mod):
    name = mod.sla.name_lookup([{"user_id": "u-1", "name": "", "surname": ""}, {"name": "no id"}])
    assert name("u-1") == "Student u-1" and name("abcdef") == "Student cdef"
