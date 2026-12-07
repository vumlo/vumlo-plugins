"""Pure unit tests for new-submission-notify."""

from datetime import UTC, datetime

from vumlo_plugins import clock


def test_read_settings_defaults_and_fallbacks(notify):
    s = notify.read_settings({})
    assert (s.mode, s.language, s.timezone) == ("immediate", "en", "UTC")

    s = notify.read_settings({"mode": "hourly_digest", "language": "uk", "timezone": " Europe/Kyiv "})
    assert (s.mode, s.language, s.timezone) == ("hourly_digest", "uk", "Europe/Kyiv")

    s = notify.read_settings({"mode": "invalid", "language": "fr", "timezone": "   "})
    assert (s.mode, s.language, s.timezone) == ("immediate", "en", "UTC")


def test_clean_and_person_name(notify):
    assert notify.clean("  Hello\u202e \n  World  ", 50) == "Hello World"
    assert notify.clean("e\u0301" + "x" * 20, 10) == "é" + "x" * 8 + "…"
    assert notify.clean(123, 20) == ""
    assert notify.person_name({"name": "Ada", "surname": "Lovelace"}) == "Ada Lovelace"
    assert notify.person_name({"name": "Ada", "surname": None}) == "Ada"
    assert notify.person_name({}) == ""


def test_parse_event_and_entry_validation(notify):
    u1 = "00000000-0000-4000-8000-000000000001"
    u2 = "00000000-0000-4000-8000-000000000002"
    u3 = "00000000-0000-4000-8000-000000000003"
    u4 = "00000000-0000-4000-8000-000000000004"
    raw = {"submission_id": u1, "course_id": u2, "assignment_id": u3, "student_id": u4}
    assert notify.parse_event(raw) == raw
    assert notify.parse_event(None) is None
    assert notify.parse_event({**raw, "student_id": "not-a-uuid"}) is None
    assert notify.parse_event({k: v for k, v in raw.items() if k != "course_id"}) is None

    good_entry = {"course_id": u2, "assignment_id": u3, "student_id": u4, "mode": "immediate", "at": 1000}
    assert notify.entry_is_valid(good_entry)
    assert not notify.entry_is_valid({**good_entry, "mode": "bad"})
    assert not notify.entry_is_valid({**good_entry, "at": "1000"})
    assert not notify.entry_is_valid({**good_entry, "course_id": "bad"})
    assert not notify.is_expired(good_entry, 1000 + notify.MAX_AGE)
    assert notify.is_expired(good_entry, 1000 + notify.MAX_AGE + 1)


def test_local_time_respects_dst_and_falls_back_to_utc(notify):
    # Europe/Kyiv switches UTC+02:00 -> UTC+03:00 on 2026-03-29 at 01:00Z
    before = datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    after = datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    assert notify.local_time(before, "Europe/Kyiv") == "2026-03-29 02:30 (Europe/Kyiv, UTC+02:00)"
    assert notify.local_time(after, "Europe/Kyiv") == "2026-03-29 04:30 (Europe/Kyiv, UTC+03:00)"
    assert notify.local_time(before, "Mars/Olympus") == "2026-03-29 00:30 (UTC, UTC+00:00)"
    assert notify.local_time(None, "Europe/Kyiv") == ""


def test_single_mail_en_and_uk(notify):
    when = clock.parse_time("2026-03-02T12:00:00Z")
    due = clock.parse_time("2026-03-02T10:00:00Z")
    line = notify.Line("Sam Student", when, late=True, attempt=2)
    subject, text = notify.single_mail("en", "UTC", line, "Essay 1", due)
    assert subject == "New submission: Essay 1"
    assert "Student: Sam Student" in text
    assert "Submitted: 2026-03-02 12:00 (UTC, UTC+00:00)" in text
    assert "Deadline: 2026-03-02 10:00 (UTC, UTC+00:00)" in text
    assert "Attempt: 2" in text
    assert "Late: yes" in text

    subject_uk, text_uk = notify.single_mail("uk", "Europe/Kyiv", notify.Line("", None, False, 1), "", None)
    assert subject_uk == "Нова робота: завдання"
    assert "Студент(ка): невідомо" in text_uk
    assert "Спроба" not in text_uk
    assert "Із запізненням" not in text_uk


def test_digest_mail_overflow_uk_and_unknown_language(notify):
    when = clock.parse_time("2026-03-02T12:00:00Z")
    groups = [
        notify.Group("Essay 1", total=4, lines=[
            notify.Line("Ada", when, late=True, attempt=2),
            notify.Line("", when, late=False, attempt=1),
        ]),
    ]
    subject, text = notify.digest_mail("en", "UTC", groups, hidden_assignments=2, hidden_submissions=5)
    assert subject == "New submissions: 9"
    assert "Essay 1 (4)" in text
    assert "- Ada — 2026-03-02 12:00 (UTC, UTC+00:00), late, attempt 2" in text
    assert "- a student — 2026-03-02 12:00 (UTC, UTC+00:00)" in text
    assert "- … and 2 more" in text
    assert "In 2 other assignments: 5" in text

    # Unknown language falls back to English in both digest_mail and _tail
    subject_fb, text_fb = notify.digest_mail("es", "UTC", groups)
    assert subject_fb == "New submissions: 4"
    assert "late, attempt 2" in text_fb

    subject_uk, text_uk = notify.digest_mail("uk", "UTC", groups, hidden_assignments=1, hidden_submissions=2)
    assert subject_uk == "Нові роботи: 6"
    assert "… ще 2" in text_uk
    assert "В інших завданнях (1): 2" in text_uk


def test_plan_digest_ranks_busiest_assignments_and_limits_items(notify):
    entries = []
    # Assignment a0 has 10 entries; a1..a10 each have 1 entry -> 11 assignments total
    for i in range(10):
        entries.append((f"s-a0-{i:02d}", {"assignment_id": "a0", "at": 100 - i}))
    for idx in range(1, 11):
        entries.append((f"s-a{idx}", {"assignment_id": f"a{idx}", "at": 200 + idx}))

    plan = notify.plan_digest(entries)
    assert len(plan.groups) == notify.MAX_ASSIGNMENTS
    assert plan.groups[0][0] == "a0"
    assert len(plan.groups[0][1]) == 10
    assert len(plan.groups[0][2]) == notify.MAX_PER_ASSIGNMENT
    # Arrival order: smallest `at` first
    assert plan.groups[0][2][0] == "s-a0-09"
    assert plan.hidden_assignments == 1
    assert plan.hidden_submissions == 1


def test_digest_key_is_order_independent_and_short(notify):
    k1 = notify.digest_key(["b", "a", "c"])
    k2 = notify.digest_key(["c", "a", "b"])
    assert k1 == k2
    assert k1.startswith("digest:")
    assert len(k1) <= 100
