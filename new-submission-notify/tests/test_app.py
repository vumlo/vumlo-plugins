"""End-to-end tests for new-submission-notify against FakeCore."""

from datetime import timedelta

from vumlo_plugins import clock


def _setup_course(fake, *, due_at="2026-03-02T15:00:00Z"):
    course = fake.add_course("Algorithms")
    teacher = fake.add_user("Ada", "Teacher", role="teacher")
    student = fake.add_user("Sam", "Student")
    fake.enroll(course, teacher, "teacher")
    fake.enroll(course, student)
    work = fake.add_assignment(course, title="Essay 1", due_at=due_at)
    return course, teacher, student, work


async def test_immediate_mode_mails_teachers_with_late_attempt_and_dedupe(fake, plugin, app_module):
    course, teacher, student, work = _setup_course(fake, due_at="2026-03-02T11:00:00Z")
    fake.set_setting("timezone", "Europe/Kyiv", course)
    sub = fake.add_submission(work, student, attempt=2, submitted_at="2026-03-02T12:00:00Z")

    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub), event_id="evt-1")

    mails = fake.mails_to(teacher)
    assert len(mails) == 1
    mail = mails[0]
    assert mail["kind"] == app_module.KIND
    assert mail["subject"] == "New submission: Essay 1"
    assert "Student: Sam Student" in mail["text"]
    assert "Attempt: 2" in mail["text"]
    assert "Late: yes" in mail["text"]
    assert "Europe/Kyiv" in mail["text"]
    assert mail["link_path"] == f"/course/grade?id={course['id']}&item={work['id']}&student={student['id']}"
    assert mail["dedupe_key"] == sub["id"]
    assert plugin.state.get(app_module.PENDING, sub["id"]) is None
    assert plugin.state.get(app_module.NOTIFIED, sub["id"]) is True

    # Same event id and a different event id for the same submission send nothing more
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub), event_id="evt-1")
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub), event_id="evt-2")
    assert len(fake.mails_to(teacher)) == 1


async def test_hourly_digest_groups_submissions_and_picks_link(fake, plugin, app_module):
    course, teacher, student, work1 = _setup_course(fake)
    work2 = fake.add_assignment(course, title="Essay 2", due_at="2026-03-02T11:00:00Z")
    fake.set_setting("mode", "hourly_digest", course)
    sub1 = fake.add_submission(work1, student, submitted_at="2026-03-02T12:00:00Z")
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub1), event_id="e1")
    assert fake.mails == []

    # Single-assignment digest links directly to the assignment grade page
    result1 = await fake.run_job(plugin, app_module.JOB)
    assert result1["ok"] is True and result1["mails"] == 1 and result1["pending"] == 0
    assert fake.mails[0]["kind"] == app_module.DIGEST_KIND
    assert fake.mails[0]["link_path"] == f"/course/grade?id={course['id']}&item={work1['id']}"

    # Two assignments -> course link, and late detection works per assignment
    sub2 = fake.add_submission(work1, student, attempt=2, submitted_at="2026-03-02T12:30:00Z")
    sub3 = fake.add_submission(work2, student, submitted_at="2026-03-02T12:30:00Z")
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub2), event_id="e2")
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub3), event_id="e3")
    result2 = await fake.run_job(plugin, app_module.JOB)
    assert result2["mails"] == 1
    digest = fake.mails[1]
    assert digest["subject"] == "New submissions: 2"
    assert digest["link_path"] == f"/course?id={course['id']}"
    assert "Essay 2 (1)" in digest["text"]
    assert "late" in digest["text"]


async def test_digest_drops_withdrawn_submissions_and_links_surviving_assignment(fake, plugin, app_module):
    course, teacher, student, work1 = _setup_course(fake)
    work2 = fake.add_assignment(course, title="Essay 2")
    fake.set_setting("mode", "hourly_digest", course)
    sub1 = fake.add_submission(work1, student)
    sub2 = fake.add_submission(work2, student)
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub1), event_id="e1")
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub2), event_id="e2")

    # Withdraw sub2: only work1 survives, so link must point to work1
    fake.submissions.pop(sub2["id"])
    res = await fake.run_job(plugin, app_module.JOB)
    assert res["mails"] == 1 and res["pending"] == 0
    assert fake.mails[0]["subject"] == "New submissions: 1"
    assert fake.mails[0]["link_path"] == f"/course/grade?id={course['id']}&item={work1['id']}"

    # When every pending submission is withdrawn, no mail is sent and pending is cleared
    sub3 = fake.add_submission(work1, student)
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub3), event_id="e3")
    fake.submissions.pop(sub3["id"])
    res2 = await fake.run_job(plugin, app_module.JOB)
    assert res2["mails"] == 0 and res2["dropped"] == 1 and res2["pending"] == 0
    assert len(fake.mails) == 1


async def test_roster_cache_and_forbidden_fallback(fake, plugin, app_module):
    course, teacher, student1, work = _setup_course(fake)
    sub1 = fake.add_submission(work, student1)
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub1), event_id="e1")
    roster_calls = lambda: sum(1 for c in fake.calls if "/members" in c.template)
    assert roster_calls() == 1

    # Second student enrolled within ROSTER_MISS_AFTER uses cached roster; after ROSTER_MISS_AFTER refreshes
    student2 = fake.add_user("Bob", "LateJoiner")
    fake.enroll(course, student2)
    sub2 = fake.add_submission(work, student2)
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub2), event_id="e2")
    assert roster_calls() == 1

    clock.advance(seconds=app_module.ROSTER_MISS_AFTER + 1)
    sub3 = fake.add_submission(work, student2)
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub3), event_id="e3")
    assert roster_calls() == 2
    assert "Student: Bob LateJoiner" in fake.mails[-1]["text"]

    # Without roster:read and no cache, falls back to "a student"
    course2 = fake.add_course("Physics")
    t2 = fake.add_user("Tina", "Prof", role="teacher")
    s3 = fake.add_user("Pat", "Pupil")
    fake.enroll(course2, t2, "teacher")
    fake.enroll(course2, s3)
    w2 = fake.add_assignment(course2, title="Lab 1")
    sub4 = fake.add_submission(w2, s3)
    fake.grant(scopes={"assignments:read", "submissions:read", "settings:read", "mail:send"})
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub4), event_id="e4")
    assert "Student: a student" in fake.mails[-1]["text"]


async def test_failures_leave_pending_for_retry_and_respect_max_failures_and_expiry(fake, plugin, app_module):
    course, teacher, student, work = _setup_course(fake)
    subs = [fake.add_submission(work, student) for _ in range(4)]

    fake.mail_configured = False
    for idx, sub in enumerate(subs):
        await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub), event_id=f"e-{idx}")
    assert len(plugin.state.items(app_module.PENDING)) == 4
    assert fake.mails == []

    # 3 consecutive failures stop the job early
    stop_res = await fake.run_job(plugin, app_module.JOB)
    assert stop_res["stopped"] is True and stop_res["mails"] == 0
    assert len(plugin.state.items(app_module.PENDING)) == 4

    # Once mail recovers, the job delivers all 4
    fake.mail_configured = True
    ok_res = await fake.run_job(plugin, app_module.JOB)
    assert ok_res["stopped"] is False and ok_res["mails"] == 4 and ok_res["pending"] == 0

    # Expired or corrupt entries are dropped on the next job run
    old_sub = fake.add_submission(work, student)
    plugin.state.set(app_module.PENDING, old_sub["id"], {
        "course_id": course["id"], "assignment_id": work["id"], "student_id": student["id"],
        "mode": "immediate", "at": clock.timestamp() - 4 * 24 * 3600,
    })
    plugin.state.set(app_module.PENDING, "corrupt", {"mode": "bad"})
    clean_res = await fake.run_job(plugin, app_module.JOB)
    assert clean_res["dropped"] == 2 and clean_res["pending"] == 0


async def test_ukrainian_mail_and_rate_limit_tally(fake, plugin, app_module):
    course, teacher, student, work = _setup_course(fake)
    teacher2 = fake.add_user("Oleh", "Second", role="teacher")
    fake.enroll(course, teacher2, "teacher")
    fake.set_setting("language", "uk", course)

    sub1 = fake.add_submission(work, student)
    await fake.deliver(plugin, "submission.submitted", fake.submission_event(sub1), event_id="e1")
    assert "Нова робота: Essay 1" in fake.mails_to(teacher)[0]["text"]
    assert len(fake.mails_to(teacher2)) == 1

    # teacher3 still has quota; teacher and teacher2 hit recipient_daily = 1
    fake.mail_limits["recipient_daily"] = 1
    teacher3 = fake.add_user("Iryna", "Third", role="teacher")
    fake.enroll(course, teacher3, "teacher")
    sub2 = fake.add_submission(work, student)
    plugin.state.set(app_module.PENDING, sub2["id"], {
        "course_id": course["id"], "assignment_id": work["id"], "student_id": student["id"],
        "mode": "immediate", "at": clock.timestamp(),
    })
    res = await fake.run_job(plugin, app_module.JOB)
    assert res["mails"] == 1 and res["accepted"] == 1
    assert res["skipped"]["rate_limited"] == 2
