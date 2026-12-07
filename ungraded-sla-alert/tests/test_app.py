"""The plugin against FakeCore: jobs in, reports and mail out, and what happens when the core misbehaves."""

import json
from datetime import timedelta

import httpx
import pytest

from vumlo_plugins import clock, validate_manifest
from vumlo_plugins.testing import signed_event

KEY = "ungraded-sla"
STUDENTS = [("Олена", "Ковальчук"), ("Іван", "Мельник"), ("Оксана", "Шевченко")]


def puts(fake):
    return [c for c in fake.calls if c.method == "PUT"]


def rows(fake, work):
    return fake.report("assignment", work, KEY)["data"]["display"]["table"]["rows"]


async def digest(world):
    return await world.fake.run_job(world.plugin, "digest")


@pytest.fixture
def world(world, plugin):
    world.plugin = plugin
    return world


# ---- the manifest ---------------------------------------------------------------------------------------------------


def test_manifest_is_accepted_and_asks_only_for_what_is_used(plugin):
    manifest = validate_manifest(plugin.manifest())
    assert sorted(manifest["scopes"]) == ["assignments:read", "mail:send", "reports:write", "roster:read",
                                          "settings:read", "submissions:read"]
    assert set(manifest["settings"]) == {"days", "send_digest"}
    assert manifest["settings"]["days"]["default"] == 3 and manifest["settings"]["send_digest"]["default"] is True
    assert [(r["method"], r["path"], r["roles"]) for r in manifest["routes"]] == [("POST", "/jobs/{name}", ["admin"])]
    assert manifest["subscribes"] == ["plugin.settings.changed"]


def test_both_jobs_are_declared(plugin):
    assert set(plugin.scheduler.jobs) == {"digest", "retry"}
    assert plugin.scheduler.jobs["digest"].cron == "0 8 * * *"


# ---- the happy path -------------------------------------------------------------------------------------------------


async def test_waiting_work_is_reported_and_the_teachers_are_mailed(world, fake):
    olena, ivan, oksana = world.enrol(STUDENTS)
    work = world.work("Курсова робота")
    world.submit(work, olena, 6)
    world.submit(work, ivan, 4)
    world.submit(work, oksana, 1)  # too young
    fake.publish_grade(work, oksana, 90)

    result = await digest(world)
    assert result["ok"] and result["waiting"] == 2 and result["mails"] == 1 and result["courses"] == 1

    report = fake.report("assignment", work, KEY)
    assert report["data"]["display"]["level"] == "alert"  # six days is twice the limit
    assert rows(fake, work) == [["Олена К.", "2026-02-24", 6, 1], ["Іван М.", "2026-02-26", 4, 1]]
    assert report["summary"] == "2 waiting 3 days or more; the oldest 6 days."

    [mail] = fake.mails
    assert mail["to_user_id"] == world.teacher["id"] and mail["kind"] == "ungraded_digest"
    assert mail["link_path"] == f"/courses/{world.course['id']}"
    assert mail["dedupe_key"] == f"sla-{world.course['id']}-2026-03-02"
    assert "Курсова робота: 2 waiting, the oldest 6 days" in mail["text"]
    for private in ("Олена", "Ковальчук", "Іван", olena["id"]):
        assert private not in mail["text"] and private not in mail["subject"]
    assert not fake.mails_to(olena)  # students never get this mail


async def test_nothing_waiting_writes_nothing_and_sends_nothing(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work(), olena, 1)
    result = await digest(world)
    assert result["ok"] and result.get("waiting", 0) == 0
    assert puts(fake) == [] and fake.mails == []


async def test_empty_course_and_a_course_without_submissions(world, fake):
    world.work("Empty")
    result = await digest(world)
    assert result["ok"] and puts(fake) == [] and fake.mails == []


async def test_no_assignments_at_all(plugin, fake):
    assert (await fake.run_job(plugin, "digest")) == {"job": "digest", "ok": True}


async def test_one_student_one_teacher(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 3)  # exactly at the limit
    await digest(world)
    assert rows(fake, work)[0][:1] == ["Олена К."]
    assert len(fake.mails) == 1


async def test_two_courses_get_their_own_digest_for_their_own_teachers(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work("A"), olena, 5)
    other = fake.add_course("Geometry")
    boss = fake.add_user("Bohdan", "Boss", role="teacher")
    fake.enroll(other, boss, "teacher")
    pupil = fake.add_user("Petro", "Pupil")
    fake.enroll(other, pupil)
    fake.add_submission(world.work("B", course=other), pupil, text="x", submitted_at="2026-02-20T00:00:00Z")
    await digest(world)
    assert [m["to_user_id"] for m in fake.mails] == [world.teacher["id"], boss["id"]]
    assert [m["course_id"] for m in fake.mails] == [world.course["id"], other["id"]]


async def test_assignments_without_submissions_by_kind_are_not_read(world, fake):
    world.work("Reading", kind="no_submission")
    await digest(world)
    assert not [c for c in fake.calls if c.template.endswith("/submissions")]


async def test_quiz_attempts_are_read_like_any_submission(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    quiz = world.work("Quiz", kind="quiz")
    world.submit(quiz, olena, 5)
    await digest(world)
    assert rows(fake, quiz)[0][0] == "Олена К."


# ---- idempotency ----------------------------------------------------------------------------------------------------


async def test_running_the_job_twice_leaves_one_report_and_one_mail(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    first = await digest(world)
    second = await digest(world)
    assert first["mails"] == 1 and second["mails"] == 0 and second["mails_skipped"] == 1
    assert len(fake.mails) == 1
    assert list(fake.reports_for("assignment", work)) == [KEY]


async def test_the_next_day_mails_again_while_work_still_waits(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work(), olena, 5)
    await digest(world)
    clock.advance(days=1)
    await digest(world)
    assert [m["dedupe_key"][-10:] for m in fake.mails] == ["2026-03-02", "2026-03-03"]


async def test_grading_removes_the_report_and_stops_the_mail(world, fake):
    olena, ivan, _ = world.enrol(STUDENTS)
    work = world.work()
    world.submit(work, olena, 5)
    world.submit(work, ivan, 5)
    await digest(world)
    assert len(rows(fake, work)) == 2

    fake.publish_grade(work, olena, 80, published_at=clock.now())
    clock.advance(days=1)
    await digest(world)
    assert [r[0] for r in rows(fake, work)] == ["Іван М."]

    fake.publish_grade(work, ivan, 70, published_at=clock.now())
    clock.advance(days=1)
    result = await digest(world)
    assert fake.report("assignment", work, KEY) is None
    assert result["mails"] == 0 and len(fake.mails) == 2
    deletes = [c for c in fake.calls if c.method == "DELETE"]
    assert len(deletes) == 1
    clock.advance(days=1)
    await digest(world)
    assert len([c for c in fake.calls if c.method == "DELETE"]) == 1  # nothing to delete the third time


async def test_a_resubmission_after_the_grade_waits_again(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 9)
    fake.publish_grade(work, olena, 50, published_at=clock.now() - timedelta(days=8))
    world.submit(work, olena, 4, attempt=2)
    await digest(world)
    assert rows(fake, work) == [["Олена К.", "2026-02-26", 4, 1]]


async def test_an_assignment_deleted_after_a_report_does_not_break_the_job(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    await digest(world)
    fake.delete_assignment(work)
    clock.advance(days=1)
    assert (await digest(world))["ok"]


# ---- settings -------------------------------------------------------------------------------------------------------


async def test_the_days_setting_of_a_course_moves_the_limit(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 4)
    fake.set_setting("days", 5, world.course)
    await digest(world)
    assert fake.report("assignment", work, KEY) is None and fake.mails == []
    fake.set_setting("days", 2, world.course)
    plugin = world.plugin
    await fake.deliver(plugin, "plugin.settings.changed", {}, force=True)  # the cache is dropped, as the core does
    await digest(world)
    assert fake.report("assignment", work, KEY)["data"]["limit_days"] == 2


async def test_send_digest_off_still_writes_the_reports(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.set_setting("send_digest", False, world.course)
    result = await digest(world)
    assert fake.report("assignment", work, KEY) and fake.mails == [] and result["mails"] == 0


async def test_defaults_work_when_settings_cannot_be_read(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.grant(scopes={"assignments:read", "submissions:read", "roster:read", "reports:write", "mail:send"})
    result = await digest(world)
    assert result["ok"] and fake.report("assignment", work, KEY) and len(fake.mails) == 1


# ---- roster, privacy, opt-out ----------------------------------------------------------------------------------------


async def test_without_the_roster_scope_names_are_anonymous(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.grant(scopes={"assignments:read", "submissions:read", "reports:write", "settings:read", "mail:send"})
    await digest(world)
    assert rows(fake, work)[0][0] == f"Student {olena['id'][-4:]}"
    assert len(fake.mails) == 1  # the audience is chosen by the core, not by a roster read


async def test_a_student_who_left_the_course_is_not_chased(world, fake):
    olena, ivan, _ = world.enrol(STUDENTS)
    work = world.work()
    world.submit(work, olena, 5)
    world.submit(work, ivan, 5)
    fake.unenroll(world.course, ivan)
    await digest(world)
    assert [r[0] for r in rows(fake, work)] == ["Олена К."]
    assert {"label": "Rows left out (not on the roster)", "value": "1"} in \
        fake.report("assignment", work, KEY)["data"]["display"]["facts"]


async def test_reports_hold_no_ids_and_no_addresses(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    await digest(world)
    text = json.dumps(fake.report("assignment", work, KEY), ensure_ascii=False) + json.dumps(fake.mails)
    assert olena["id"] not in text and "@" not in text


async def test_a_teacher_who_opted_out_gets_no_mail_but_the_report_stays(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.opt_out(world.teacher, "ungraded_digest")
    result = await digest(world)
    assert result["mails"] == 0 and result["mails_skipped"] == 1 and fake.mails == []
    assert fake.report("assignment", work, KEY)


async def test_a_course_without_teachers_still_gets_reports(world, fake):
    fake.unenroll(world.course, world.teacher)
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    result = await digest(world)
    assert result["ok"] and result["mails"] == 0 and fake.report("assignment", work, KEY)


async def test_a_course_outside_the_grant_is_never_touched(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work("A"), olena, 5)
    other = fake.add_course("Secret")
    pupil = fake.add_user("Petro", "Pupil")
    fake.enroll(other, pupil)
    hidden = world.work("B", course=other)
    world.submit(hidden, pupil, 9)
    fake.grant(courses=[world.course])
    await digest(world)
    assert fake.report("assignment", hidden, KEY) is None
    assert [m["course_id"] for m in fake.mails] == [world.course["id"]]


# ---- mail trouble ---------------------------------------------------------------------------------------------------


async def test_mail_not_configured_keeps_the_reports_and_the_job_ok(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.mail_configured = False
    result = await digest(world)
    assert result["ok"] and result["mails"] == 0 and fake.report("assignment", work, KEY)
    assert world.plugin.state.items("retry") == {}


async def test_mail_rate_limit_is_retried_the_same_day_without_a_second_mail(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work(), olena, 5)
    fake.fail("POST", "/mail", 429, times=20, retry_after=3600)  # longer than the client waits inside a request
    result = await digest(world)
    assert result["ok"] and result["retry"] == 1 and fake.mails == [] and fake.slept == []
    assert list(world.plugin.state.items("retry")) == [world.course["id"]]

    fake._failures.clear()
    clock.advance(minutes=30)
    retried = await fake.run_job(world.plugin, "retry")
    assert retried["ok"] and retried["retried"] == 1 and retried["mails"] == 1
    assert world.plugin.state.items("retry") == {}
    again = await fake.run_job(world.plugin, "retry")
    assert again["retried"] == 0 and len(fake.mails) == 1


# ---- core failures --------------------------------------------------------------------------------------------------


async def test_a_429_with_retry_after_is_waited_out(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.fail("GET", "/submissions", 429, times=1, retry_after=2)
    result = await digest(world)
    assert result["ok"] and fake.slept == [2.0] and fake.report("assignment", work, KEY)


async def test_a_course_the_core_cannot_serve_is_retried_and_the_others_go_on(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    bad = world.work("Bad")
    world.submit(bad, olena, 5)
    other = fake.add_course("Geometry")
    pupil = fake.add_user("Petro", "Pupil")
    fake.enroll(other, pupil)
    good = world.work("Good", course=other)
    world.submit(good, pupil, 5)
    fake.fail("GET", f"{bad['id']}/submissions", 500, times=20)

    result = await digest(world)
    assert result["ok"] and result["retry"] == 1 and result["courses"] == 1
    assert fake.report("assignment", good, KEY) and fake.report("assignment", bad, KEY) is None

    fake._failures.clear()
    clock.advance(minutes=30)
    retried = await fake.run_job(world.plugin, "retry")
    assert retried["retried"] == 1 and fake.report("assignment", bad, KEY)
    assert [m["course_id"] for m in fake.mails] == [world.course["id"]]  # the other course has no teacher


async def test_when_the_assignment_list_fails_the_job_fails_and_the_retry_runs_everything(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.fail("GET", "/assignments", 503, times=20)
    # Through the core a failing job is a 502 (a 5xx is not passed on), so look at the plugin's own answer.
    response = await fake.call(world.plugin, "POST", "/jobs/digest", user=fake.admin, strict=False)
    assert response.status_code == 500 and response.json() == {"job": "digest", "ok": False, "error": "Unavailable"}
    assert "*" in world.plugin.state.items("retry")

    fake._failures.clear()
    clock.advance(minutes=30)
    retried = await fake.run_job(world.plugin, "retry")
    assert retried["ok"] and fake.report("assignment", work, KEY)
    assert world.plugin.state.items("retry") == {}


async def test_a_retry_entry_from_yesterday_is_dropped_for_the_daily_job(world, fake):
    world.plugin.state.set("retry", world.course["id"], {"day": "2026-03-01"})
    result = await fake.run_job(world.plugin, "retry")
    assert result == {"job": "retry", "ok": True, "retried": 0}
    assert world.plugin.state.items("retry") == {}


async def test_an_assignment_that_vanished_is_skipped(world, fake):
    olena, ivan, _ = world.enrol(STUDENTS)
    gone, kept = world.work("Gone"), world.work("Kept")
    world.submit(gone, olena, 5)
    world.submit(kept, ivan, 5)
    fake.fail("GET", f"{gone['id']}/submissions", 404, times=5)
    result = await digest(world)
    assert result["ok"] and fake.report("assignment", gone, KEY) is None and fake.report("assignment", kept, KEY)


async def test_a_course_that_left_the_grant_midway_is_dropped_not_retried(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work(), olena, 5)
    fake.fail("GET", "/members", 403, times=1)  # roster refused: names go anonymous, the rest works
    assert (await digest(world))["ok"]
    fake.fail("PUT", "/reports/", 403, times=1)
    clock.advance(days=1)
    result = await digest(world)
    assert result["ok"] and result["failed"] == 1 and world.plugin.state.items("retry") == {}


async def test_a_failing_report_write_is_retried(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    work = world.work()
    world.submit(work, olena, 5)
    fake.fail("PUT", "/reports/", 502, times=20)
    result = await digest(world)
    assert result["retry"] == 1 and fake.mails == []
    fake._failures.clear()
    clock.advance(minutes=30)
    await fake.run_job(world.plugin, "retry")
    assert fake.report("assignment", work, KEY) and len(fake.mails) == 1


# ---- time zone -------------------------------------------------------------------------------------------------------


async def test_the_digest_belongs_to_the_local_day_across_the_daylight_saving_change(world, fake, monkeypatch):
    """Kyiv switches to summer time on 2026-03-29 at 03:00 local (01:00 UTC). 22:30Z on the 28th is already the 29th
    there; 20:30Z on the 29th is still the 29th (23:30 local); 21:30Z is the 30th."""
    monkeypatch.setenv("VUMLO_TZ", "Europe/Kyiv")
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work(), olena, 5)

    clock.freeze("2026-03-28T22:30:00Z")
    await digest(world)
    clock.freeze("2026-03-29T20:30:00Z")
    again = await digest(world)
    clock.freeze("2026-03-29T21:30:00Z")
    await digest(world)
    assert again["mails"] == 0 and again["mails_skipped"] == 1
    assert [m["dedupe_key"][-10:] for m in fake.mails] == ["2026-03-29", "2026-03-30"]


async def test_an_unknown_timezone_falls_back_to_utc(world, fake, monkeypatch):
    monkeypatch.setenv("VUMLO_TZ", "Mars/Olympus")
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work(), olena, 5)
    await digest(world)
    assert fake.mails[0]["dedupe_key"].endswith("2026-03-02")


# ---- big input -------------------------------------------------------------------------------------------------------


async def test_a_thousand_waiting_students_give_one_cut_report_and_one_mail(world, fake):
    work = world.work("Big")
    people = [fake.add_user(f"Студент{i}", f"Прізвище{i}") for i in range(1000)]
    for person in people:
        fake.enroll(world.course, person)
        fake.add_submission(work, person, text="x", submitted_at="2026-02-20T00:00:00Z")
    result = await digest(world)
    assert result["ok"] and result["waiting"] == 1000 and len(fake.mails) == 1
    report = fake.report("assignment", work, KEY)
    assert len(report["data"]["display"]["table"]["rows"]) <= 200
    assert report["summary"].startswith("1000 waiting")
    assert len(json.dumps(report["data"], ensure_ascii=False).encode()) <= 16 * 1024


# ---- the HTTP surface ------------------------------------------------------------------------------------------------


async def test_job_route_is_for_administrators_only(world, fake):
    (olena,) = world.enrol(STUDENTS[:1])
    assert (await fake.call(world.plugin, "POST", "/jobs/digest", user=olena)).status_code == 403
    assert (await fake.call(world.plugin, "POST", "/jobs/digest", user=world.teacher)).status_code == 403
    assert (await fake.call(world.plugin, "POST", "/jobs/digest")).status_code == 401
    assert (await fake.call(world.plugin, "POST", "/jobs/digest", user=fake.admin)).status_code == 200
    assert (await fake.call(world.plugin, "POST", "/jobs/nothing", user=fake.admin)).status_code == 404


async def test_a_call_with_a_bad_signature_is_refused_before_anything_runs(world, fake):
    transport = httpx.ASGITransport(app=world.plugin.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://plugin.test") as http:
        unsigned = await http.post("/jobs/digest")
        forged = await http.post("/jobs/digest", headers={
            "x-vumlo-timestamp": str(clock.timestamp()), "x-vumlo-nonce": "n1", "x-vumlo-user": fake.admin["id"],
            "x-vumlo-role": "admin", "x-vumlo-signature": "sha256=" + "0" * 64})
    assert unsigned.status_code == 401 and forged.status_code == 401
    assert fake.calls == []


async def test_an_event_with_a_bad_signature_is_refused(world, fake):
    body, headers = signed_event("another-secret", "plugin.settings.changed", {})
    transport = httpx.ASGITransport(app=world.plugin.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://plugin.test") as http:
        response = await http.post("/events", content=body, headers=headers)
    assert response.status_code == 401


async def test_a_duplicate_settings_event_is_harmless(world, fake):
    first = await fake.deliver(world.plugin, "plugin.settings.changed", {}, event_id="evt-1", force=True)
    second = await fake.deliver(world.plugin, "plugin.settings.changed", {}, event_id="evt-1", force=True)
    assert first.status_code == second.status_code == 202


async def test_logs_carry_no_names_tokens_or_secrets(world, fake, capsys):
    (olena,) = world.enrol(STUDENTS[:1])
    world.submit(world.work(), olena, 5)
    await digest(world)
    logged = capsys.readouterr().out
    assert "course scanned" in logged
    for private in ("Олена", "Ковальчук", olena["id"], fake.token, fake.secret):
        assert private not in logged
