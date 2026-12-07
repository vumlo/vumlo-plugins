"""The plugin against FakeCore: events and jobs in, reports and mail out, and what happens when the core misbehaves."""

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest

from vumlo_plugins import clock, validate_manifest
from vumlo_plugins.testing import signed_event

KEY = "at-risk"
KIND = "at_risk_digest"
CYRILLIC = [("Олена", "Ковальчук"), ("Іван", "Мельник"), ("Оксана", "Шевченко"), ("Андрій", "Бондаренко"),
            ("Марія", "Ткаченко")]


@pytest.fixture
def scene(world):
    """Four assignments, all past due. Олена hands in nothing (4 missing: high), Іван two (2 missing: medium), Оксана
    everything with 90 (low), Андрій everything late (4 late: medium), Марія everything with 30 (average 30: high)."""
    people = world.enrol(CYRILLIC)
    works = world.work(4)
    olena, ivan, oksana, andrii, maria = people
    for w in works[:2]:
        world.hand_in(w, ivan)
    for w in works:
        world.hand_in(w, oksana)
        world.grade(w, oksana, 90)
        world.hand_in(w, andrii, late=True, day=5)
        world.hand_in(w, maria)
        world.grade(w, maria, 30)
    world.people, world.works = people, works
    return world


def event_data(world, **extra):
    return {"course_id": world.course["id"], "student_id": world.teacher["id"], **extra}


async def submitted(world, plugin, **kw):
    return await world.fake.deliver(plugin, "submission.submitted", event_data(world, assignment_id=world.works[0]["id"],
                                                                                submission_id=world.teacher["id"]), **kw)


def report(world):
    return world.fake.report("course", world.course, KEY)


def shown(world):
    return report(world)["data"]["display"]


def puts(fake):
    return [c for c in fake.calls if c.method == "PUT"]


def digests(fake):
    return [m for m in fake.mails if m["kind"] == KIND]


# ---- the plugin as the core sees it --------------------------------------------------------------------------


def test_the_manifest_is_valid_small_and_honest(plugin):
    manifest = validate_manifest(plugin.manifest())
    assert manifest["id"] == "at-risk-students"
    assert set(manifest["subscribes"]) == {"submission.submitted", "grade.published", "enrollment.changed",
                                           "plugin.settings.changed"}
    assert sorted(manifest["scopes"]) == ["assignments:read", "grades:read", "mail:send", "reports:write",
                                          "roster:read", "settings:read", "submissions:read"]
    assert {(r["method"], r["path"], tuple(r["roles"])) for r in manifest["routes"]} == {
        ("POST", "/jobs/{name}", ("admin",))}
    assert all(s["scope"] == "course" and "default" in s for s in manifest["settings"].values())


async def test_the_server_starts_with_its_scheduler_and_stops(plugin, fake):
    async with plugin.app.router.lifespan_context(plugin.app):
        assert plugin.scheduler._scheduler is not None
        async with fake._plugin_http(plugin) as http:
            health = (await http.get("/health")).json()
    assert health["jobs"] == ["daily-refresh", "flush", "weekly-digest"] and plugin.scheduler._scheduler is None
    assert plugin.scheduler.jobs["daily-refresh"].cron == "0 6 * * *"
    assert plugin.scheduler.jobs["weekly-digest"].cron == "30 6 * * 1"


# ---- the happy path ------------------------------------------------------------------------------------------


async def test_an_event_writes_the_course_report_with_the_rule_shown(scene, plugin):
    response = await submitted(scene, plugin)
    assert response.status_code == 202
    assert report(scene)["summary"] == "2 at high risk and 2 at medium risk out of 5 students."
    d = shown(scene)
    assert d["level"] == "alert" and d["title"] == "Students at risk"
    assert d["table"]["columns"] == ["Student", "Risk", "Missing", "Late", "Average %", "Trend", "Why"]
    assert d["table"]["rows"] == [
        ["Олена К.", "high", 4, 0, "", "", "4 missing"],
        ["Марія Т.", "high", 0, 0, 30.0, "0", "average 30%"],
        ["Іван М.", "medium", 2, 0, "", "", "2 missing"],
        ["Андрій Б.", "medium", 0, 4, "", "", "4 late"],
    ]
    facts = {f["label"]: f["value"] for f in d["facts"]}
    assert facts["Students"] == "5" and facts["High risk"] == "2" and facts["Low risk"] == "1"
    assert facts["Assignments past deadline"] == "4" and facts["Assignments with grades"] == "4"
    assert "4 or more missing" in facts["High risk if"] and "below 70%" in facts["Medium risk if"]
    assert report(scene)["data"]["counts"] == {"students": 5, "high": 2, "medium": 2}


@pytest.mark.parametrize("event_type", ["submission.submitted", "grade.published", "enrollment.changed"])
async def test_each_trigger_writes_the_report(scene, plugin, event_type):
    await scene.fake.deliver(plugin, event_type, event_data(scene))
    assert report(scene) is not None and scene.fake.mails == []  # events never mail


async def test_reruns_replace_the_report_under_one_key(scene, plugin):
    await submitted(scene, plugin)
    scene.hand_in(scene.works[2], scene.people[0])
    scene.hand_in(scene.works[3], scene.people[0])
    await submitted(scene, plugin, event_id="second")
    assert sorted(scene.fake.reports_for("course", scene.course)) == [KEY]
    rows = {r[0]: r for r in shown(scene)["table"]["rows"]}
    assert rows["Олена К."][2] == 2 and rows["Олена К."][1] == "medium"


async def test_a_clean_course_is_ok_without_a_table(world, plugin):
    people = world.enrol(CYRILLIC)
    for w in world.work(3):
        for p in people:
            world.hand_in(w, p)
            world.grade(w, p, 85)
    await world.fake.deliver(plugin, "grade.published", event_data(world))
    assert report(world)["summary"] == "No student is at risk (5 checked)."
    assert shown(world)["level"] == "ok" and "table" not in shown(world)


async def test_a_course_without_students_says_so(world, plugin):
    world.work(2)
    await world.fake.deliver(plugin, "enrollment.changed", event_data(world))
    assert report(world)["summary"] == "No students are enrolled in this course yet."
    assert shown(world)["level"] == "info" and "table" not in shown(world)


async def test_students_but_no_assignment_yet_have_nothing_to_judge(world, plugin):
    world.enrol(CYRILLIC)
    await world.fake.deliver(plugin, "enrollment.changed", event_data(world))
    assert report(world)["summary"].startswith("Nothing to judge yet")
    assert shown(world)["level"] == "ok"


async def test_one_student(world, plugin):
    (only,) = world.enrol([("Олена", "Ковальчук")])
    world.work(4)
    await world.fake.deliver(plugin, "grade.published", event_data(world))
    assert report(world)["summary"] == "1 at high risk out of 1 student."
    assert shown(world)["table"]["rows"] == [["Олена К.", "high", 4, 0, "", "", "4 missing"]]


async def test_teachers_are_not_judged(scene, plugin):
    await submitted(scene, plugin)
    assert "Tara" not in json.dumps(report(scene), ensure_ascii=False)
    assert {f["label"]: f["value"] for f in shown(scene)["facts"]}["Students"] == "5"


async def test_students_with_the_same_short_name_are_told_apart(world, plugin):
    world.enrol([("Марія", "Петренко"), ("Марія", "Пилипенко")])
    world.work(4)
    await world.fake.deliver(plugin, "grade.published", event_data(world))
    names = [r[0] for r in shown(world)["table"]["rows"]]
    assert len(set(names)) == 2 and all(n.startswith("Марія П. [") for n in names)


async def test_only_published_past_due_work_counts_and_quizzes_are_work_too(world, plugin):
    world.enrol([("Оля", "Лис")])
    world.fake.add_assignment(world.course, title="Draft", due_at="2026-02-01T00:00:00Z", published=False)
    world.fake.add_assignment(world.course, title="Later", due_at="2026-04-01T00:00:00Z")
    world.fake.add_assignment(world.course, title="Open", due_at=None)
    world.fake.add_assignment(world.course, title="Quiz", kind="quiz", due_at="2026-02-01T00:00:00Z")
    await world.fake.deliver(plugin, "grade.published", event_data(world))
    assert report(world)["summary"] == "No student is at risk (1 checked)."  # one miss, the quiz: still low
    assert {f["label"]: f["value"] for f in shown(world)["facts"]}["Assignments past deadline"] == "1"


# ---- settings ------------------------------------------------------------------------------------------------


async def test_course_settings_move_the_thresholds(scene, plugin):
    await submitted(scene, plugin)
    assert [r[1] for r in shown(scene)["table"]["rows"]] == ["high", "high", "medium", "medium"]
    scene.fake.set_setting("missing_medium", 3, scene.course)
    scene.fake.set_setting("late_medium", 10, scene.course)
    scene.fake.set_setting("late_high", 10, scene.course)
    await scene.fake.deliver(plugin, "plugin.settings.changed", {})
    await submitted(scene, plugin, event_id="after-settings")
    rows = {r[0]: r[1] for r in shown(scene)["table"]["rows"]}
    assert rows == {"Олена К.": "high", "Марія Т.": "high"}  # Іван (2 missing) and Андрій (4 late) are low now
    assert "3 or more missing" in {f["label"]: f["value"] for f in shown(scene)["facts"]}["Medium risk if"]


async def test_every_setting_is_a_course_setting_with_a_default(plugin):
    specs = plugin.setting_specs
    assert set(specs) == {"missing_medium", "missing_high", "late_medium", "late_high", "average_medium",
                          "average_high", "trend_drop", "min_graded", "digest_enabled"}
    assert all(s["scope"] == "course" and "default" in s for s in specs.values())


async def test_the_clock_alone_makes_a_student_miss_work(world, plugin):
    world.enrol([("Оля", "Лис")])
    world.fake.add_assignment(world.course, title="Soon", due_at="2026-03-03T12:00:00Z")
    world.fake.set_setting("missing_medium", 1, world.course)
    world.fake.set_setting("missing_high", 1, world.course)
    await world.fake.run_job(plugin, "daily-refresh")
    assert report(world)["summary"].startswith("Nothing to judge yet")
    clock.advance(days=2)
    result = await world.fake.run_job(plugin, "daily-refresh")
    assert result["ok"] and result["courses"] == 1
    assert report(world)["summary"] == "1 at high risk out of 1 student."


# ---- duplicate delivery, bursts, bad input ---------------------------------------------------------------------


async def test_the_same_event_delivered_twice_is_handled_once(scene, plugin):
    await submitted(scene, plugin, event_id="same")
    first = len(puts(scene.fake))
    response = await submitted(scene, plugin, event_id="same")
    assert response.status_code == 202 and len(puts(scene.fake)) == first == 1


async def test_a_burst_of_events_while_a_pass_runs_costs_one_more_pass(scene, plugin, mod, monkeypatch):
    started, release, passes = asyncio.Event(), asyncio.Event(), []
    real = mod.app.publish

    async def slow(course_id):
        passes.append(course_id)
        started.set()
        await release.wait()
        return await real(course_id)

    monkeypatch.setattr(mod.app, "publish", slow)
    first = asyncio.create_task(mod.app.refresh(scene.course["id"]))
    await started.wait()
    await asyncio.gather(*[mod.app.refresh(scene.course["id"]) for _ in range(30)])  # they only ask for one more
    assert passes == [scene.course["id"]]
    release.set()
    await first
    assert len(passes) == 2 and report(scene) is not None and mod.app._running == {}


async def test_a_burst_of_delivered_events_is_all_handled(scene, plugin):
    await asyncio.gather(*[
        scene.fake.deliver(plugin, "grade.published", event_data(scene), event_id=f"burst-{i}", wait=False)
        for i in range(30)])
    await plugin.drain()
    assert report(scene)["summary"].startswith("2 at high risk") and plugin.state.items("dirty") == {}


async def test_an_event_with_a_bad_signature_is_refused_and_nothing_is_read(scene, plugin):
    body, headers = signed_event(scene.fake.secret, "grade.published", event_data(scene))
    async with scene.fake._plugin_http(plugin) as http:
        bad = await http.post("/events", content=body, headers={**headers, "x-vumlo-signature": "sha256=" + "0" * 64})
        unsigned = await http.post("/events", content=body)
        other = signed_event("someone-else", "grade.published", event_data(scene))
        forged = await http.post("/events", content=other[0], headers=other[1])
        old = signed_event(scene.fake.secret, "grade.published", event_data(scene), timestamp=1)
        stale = await http.post("/events", content=old[0], headers=old[1])
    assert (bad.status_code, unsigned.status_code, forged.status_code, stale.status_code) == (401, 401, 401, 401)
    await plugin.drain()
    assert scene.fake.calls == [] and plugin.state.items("dirty") == {}


async def test_events_with_junk_ids_are_accepted_and_ignored(world, plugin, capsys):
    for data in ({}, {"course_id": "../x"}, {"course_id": 5}, {"course_id": None}, {"course_id": ["a"]}):
        assert (await world.fake.deliver(plugin, "grade.published", data)).status_code == 202
    assert world.fake.calls == [] and plugin.state.items("dirty") == {}
    assert capsys.readouterr().out.count("event without a course") == 5


async def test_jobs_are_for_administrators(world, plugin):
    assert (await world.fake.call(plugin, "POST", "/jobs/daily-refresh", user=world.teacher)).status_code == 403
    assert (await world.fake.call(plugin, "POST", "/jobs/daily-refresh", user=world.fake.admin)).status_code == 200
    assert (await world.fake.call(plugin, "POST", "/jobs/nope", user=world.fake.admin)).status_code == 404


# ---- the core misbehaves -------------------------------------------------------------------------------------


async def test_a_429_is_waited_out_and_the_report_still_arrives(scene, plugin):
    scene.fake.fail("GET", "/grades", 429, times=2, retry_after=1)
    await submitted(scene, plugin)
    assert scene.fake.slept == [1.0, 1.0] and report(scene) is not None


async def test_a_core_that_stays_down_leaves_the_course_marked_and_a_job_catches_up(scene, plugin):
    scene.fake.fail("GET", "/assignments", 500, times=1000)
    await submitted(scene, plugin)
    assert report(scene) is None and list(plugin.state.items("dirty")) == [scene.course["id"]]
    scene.fake._failures.clear()
    result = await scene.fake.run_job(plugin, "flush")
    assert result["ok"] and result["recomputed"] == 1
    assert report(scene) is not None and plugin.state.items("dirty") == {}


async def test_a_report_the_core_cannot_store_is_retried_later(scene, plugin):
    scene.fake.fail("PUT", "/reports/", 503, times=1000)
    await submitted(scene, plugin)
    assert plugin.state.items("dirty")
    scene.fake._failures.clear()
    await scene.fake.run_job(plugin, "flush")
    assert report(scene) is not None and plugin.state.items("dirty") == {}


async def test_it_gives_up_after_an_hour_of_failures(scene, plugin):
    scene.fake.fail("GET", "/members", 500, times=100000)
    await submitted(scene, plugin)
    for _ in range(12):
        await scene.fake.run_job(plugin, "flush")
    assert plugin.state.items("dirty") == {}
    scene.fake._failures.clear()
    await scene.fake.run_job(plugin, "daily-refresh")  # the daily run is the safety net
    assert report(scene) is not None


async def test_a_vanished_course_or_a_withdrawn_scope_is_not_retried(scene, plugin, capsys):
    await scene.fake.deliver(plugin, "grade.published", {"course_id": "00000000-0000-4000-8000-0000000fffff"},
                             force=True)
    assert plugin.state.items("dirty") == {}  # 404
    scene.fake.grant(scopes=["assignments:read", "reports:write", "settings:read", "submissions:read",
                             "grades:read"])  # no roster:read
    await submitted(scene, plugin, event_id="no-roster")
    assert plugin.state.items("dirty") == {} and not puts(scene.fake)  # 403
    assert capsys.readouterr().out.count("cannot write the report") == 2


async def test_a_report_the_core_refuses_is_dropped_without_a_loop(scene, plugin):
    scene.fake.fail("PUT", "/reports/", 422, times=100)
    await submitted(scene, plugin)
    assert plugin.state.items("dirty") == {}


async def test_an_assignment_deleted_while_reading_is_left_out_not_missed(scene, plugin):
    victim = scene.works[0]
    scene.fake.fail("GET", f"/assignments/{victim['id']}/submissions", 404, times=100)
    await submitted(scene, plugin)
    rows = {r[0]: r for r in shown(scene)["table"]["rows"]}
    assert rows["Олена К."][2] == 3  # four assignments, one gone: three missing
    assert {f["label"]: f["value"] for f in shown(scene)["facts"]}["Assignments past deadline"] == "3"


async def test_settings_the_core_cannot_give_fall_back_to_the_defaults(scene, plugin):
    scene.fake.fail("GET", "/settings", 500, times=100)
    await submitted(scene, plugin)
    assert report(scene)["summary"].startswith("2 at high risk")


# ---- the daily job ------------------------------------------------------------------------------------------


async def test_the_daily_job_writes_every_course_and_survives_one_failing(world, plugin):
    other = world.fake.add_course("Geometry")
    for course in (world.course, other):
        student = world.fake.add_user("Тарас", "Лис")
        world.fake.enroll(course, student)
        for i in range(4):
            world.fake.add_assignment(course, title=f"HW {i}", due_at="2026-02-01T00:00:00Z")
    world.fake.fail("PUT", f"/courses/{other['id']}/reports", 500, times=1000)
    result = await world.fake.run_job(plugin, "daily-refresh")
    assert result["ok"] and (result["courses"], result["failed"]) == (1, 1)
    assert world.fake.report("course", world.course, KEY) is not None


async def test_the_daily_job_with_nothing_to_do(world, plugin):
    result = await world.fake.run_job(plugin, "daily-refresh")
    assert result == {"courses": 0, "failed": 0, "job": "daily-refresh", "ok": True}


async def test_the_daily_job_reports_a_dead_core_as_failed(world, plugin):
    world.fake.fail("GET", "/assignments", 500, times=1000)
    response = await world.fake.call(plugin, "POST", "/jobs/daily-refresh", user=world.fake.admin, strict=False)
    assert response.status_code == 500 and response.json()["ok"] is False


async def test_running_the_daily_job_twice_changes_nothing(scene, plugin):
    await scene.fake.run_job(plugin, "daily-refresh")
    first = report(scene)["data"]
    await scene.fake.run_job(plugin, "daily-refresh")
    assert report(scene)["data"] == first and sorted(scene.fake.reports_for("course", scene.course)) == [KEY]


# ---- the weekly digest ---------------------------------------------------------------------------------------


@pytest.fixture
def staff(scene):
    """Two more teachers and an assistant; students must never get the digest."""
    people = {}
    for name, role in (("Тетяна", "teacher"), ("Богдан", "teacher"), ("Ася", "assistant")):
        person = scene.fake.add_user(name, "Викладач", role="teacher")
        scene.fake.enroll(scene.course, person, role)
        people[name] = person
    scene.staff = [scene.teacher, *people.values()]
    return scene


async def test_the_digest_goes_to_the_teachers_and_not_to_the_students(staff, plugin):
    result = await staff.fake.run_job(plugin, "weekly-digest")
    assert result["ok"] and result["outcomes"] == {"sent": 1}
    mails = digests(staff.fake)
    assert sorted(m["to_user_id"] for m in mails) == sorted(p["id"] for p in staff.staff)
    mail = mails[0]
    assert mail["subject"] == "Weekly digest: 2 high and 2 medium risk students"
    assert mail["link_path"] == f"/courses/{staff.course['id']}"
    assert mail["dedupe_key"] == f"at-risk-digest:{staff.course['id']}:2026-W10"
    text = mail["text"]
    assert "High risk (2)\n- Олена К.: 4 missing\n- Марія Т.: average 30%" in text
    assert "Medium risk (2)\n- Іван М.: 2 missing\n- Андрій Б.: 4 late" in text
    assert "How this is decided:" in text and "4 or more missing" in text
    assert "@" not in text and not any(p["id"] in text for p in staff.people)


async def test_the_digest_is_sent_once_a_week_however_often_the_job_runs(staff, plugin):
    for _ in range(3):
        await staff.fake.run_job(plugin, "weekly-digest")
    assert len(digests(staff.fake)) == len(staff.staff)
    clock.advance(days=7)
    await staff.fake.run_job(plugin, "weekly-digest")
    assert len(digests(staff.fake)) == 2 * len(staff.staff)


async def test_a_teacher_who_opted_out_gets_nothing_and_the_others_do(staff, plugin):
    staff.fake.opt_out(staff.teacher, KIND)
    await staff.fake.run_job(plugin, "weekly-digest")
    assert staff.fake.mails_to(staff.teacher) == [] and len(digests(staff.fake)) == len(staff.staff) - 1


async def test_no_one_at_risk_means_no_mail(world, plugin):
    people = world.enrol(CYRILLIC)
    for w in world.work(3):
        for p in people:
            world.hand_in(w, p)
            world.grade(w, p, 95)
    result = await world.fake.run_job(plugin, "weekly-digest")
    assert result["outcomes"] == {"nothing": 1} and world.fake.mails == []


async def test_a_course_can_switch_the_digest_off(staff, plugin):
    staff.fake.set_setting("digest_enabled", False, staff.course)
    result = await staff.fake.run_job(plugin, "weekly-digest")
    assert result["outcomes"] == {"disabled": 1} and staff.fake.mails == []


async def test_mail_not_configured_is_reported_not_raised(staff, plugin):
    staff.fake.mail_configured = False
    result = await staff.fake.run_job(plugin, "weekly-digest")
    assert result["ok"] and result["outcomes"] == {"mail-off": 1} and plugin.state.items("digest_retry") == {}


async def test_mail_scope_not_granted_is_reported_not_raised(staff, plugin):
    staff.fake.grant(scopes=["assignments:read", "roster:read", "grades:read", "submissions:read", "reports:write",
                             "settings:read"])
    result = await staff.fake.run_job(plugin, "weekly-digest")
    assert result["ok"] and result["outcomes"] == {"mail-off": 1}


async def test_a_rate_limited_digest_is_sent_by_the_flush_job_the_same_week(staff, plugin):
    staff.fake.fail("POST", "/mail", 429, times=1000, retry_after=5)
    result = await staff.fake.run_job(plugin, "weekly-digest")
    assert result["outcomes"] == {"retry": 1} and staff.fake.mails == []
    assert plugin.state.items("digest_retry") == {staff.course["id"]: {"week": "2026-W10"}}
    staff.fake._failures.clear()
    flushed = await staff.fake.run_job(plugin, "flush")
    assert flushed["digests_retried"] == 1 and len(digests(staff.fake)) == len(staff.staff)
    assert plugin.state.items("digest_retry") == {}


async def test_a_retry_from_an_earlier_week_is_dropped_not_sent(staff, plugin):
    plugin.state.set("digest_retry", staff.course["id"], {"week": "2026-W09"})
    await staff.fake.run_job(plugin, "flush")
    assert staff.fake.mails == [] and plugin.state.items("digest_retry") == {}


async def test_one_course_failing_does_not_stop_the_other_digests(staff, plugin):
    other = staff.fake.add_course("Geometry")
    teacher = staff.fake.add_user("Ліна", "Лис", role="teacher")
    student = staff.fake.add_user("Тарас", "Лис")
    staff.fake.enroll(other, teacher, "teacher")
    staff.fake.enroll(other, student)
    for i in range(4):
        staff.fake.add_assignment(other, title=f"HW {i}", due_at="2026-02-01T00:00:00Z")
    staff.fake.fail("GET", f"/courses/{staff.course['id']}/members", 404, times=1000)
    result = await staff.fake.run_job(plugin, "weekly-digest")
    assert result["ok"] and result["outcomes"].get("failed") == 1 and result["outcomes"].get("sent") == 1
    assert [m["to_user_id"] for m in digests(staff.fake)] == [teacher["id"]]


async def test_privacy_no_address_no_id_no_name_in_logs(staff, plugin, capsys):
    await submitted(staff, plugin)
    await staff.fake.run_job(plugin, "weekly-digest")
    text = json.dumps([report(staff), staff.fake.mails], ensure_ascii=False)
    assert "@" not in text and "address" not in text
    assert not any(p["id"] in text for p in staff.people)
    logs = capsys.readouterr().out
    assert "Ковальчук" not in logs and "Олена" not in logs and not any(p["id"] in logs for p in staff.people)


async def test_every_scope_the_plugin_declares_is_used(staff, plugin):
    await submitted(staff, plugin)
    await staff.fake.run_job(plugin, "weekly-digest")
    used = {(c.method, c.template.split("/plugin-api/")[1].split("/")[0]) for c in staff.fake.calls}
    assert used >= {("GET", "assignments"), ("GET", "courses"), ("GET", "grades"), ("GET", "settings"),
                    ("PUT", "courses"), ("POST", "mail")}


# ---- time zones ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("tz, moment, expected", [
    ("UTC", datetime(2026, 3, 1, 23, 30, tzinfo=UTC), "2026-W09"),
    ("Europe/Kyiv", datetime(2026, 3, 1, 23, 30, tzinfo=UTC), "2026-W10"),  # already Monday there
    ("Europe/Kyiv", datetime(2026, 3, 2, 3, 59, tzinfo=UTC), "2026-W10"),
    ("America/New_York", datetime(2026, 3, 2, 3, 59, tzinfo=UTC), "2026-W09"),  # still Sunday evening there
    ("UTC", datetime(2025, 12, 28, 23, 30, tzinfo=UTC), "2025-W52"),
    ("Europe/Kyiv", datetime(2025, 12, 28, 23, 30, tzinfo=UTC), "2026-W01"),  # ISO year follows the Monday
    ("UTC", datetime(2021, 1, 3, 12, 0, tzinfo=UTC), "2020-W53"),
    ("Europe/Kyiv", datetime(2026, 3, 28, 22, 30, tzinfo=UTC), "2026-W13"),  # an hour before the clocks change
    ("Europe/Kyiv", datetime(2026, 3, 29, 21, 30, tzinfo=UTC), "2026-W14"),  # after the change, +3
    ("Europe/Kyiv", datetime(2026, 10, 25, 21, 59, tzinfo=UTC), "2026-W43"),  # Sunday 23:59, the night clocks go back
    ("Europe/Kyiv", datetime(2026, 10, 25, 22, 0, tzinfo=UTC), "2026-W44"),
    ("No/Such_Zone", datetime(2026, 3, 1, 23, 30, tzinfo=UTC), "2026-W09"),  # falls back to UTC
])
def test_the_week_of_the_digest_follows_the_local_date(mod, monkeypatch, tz, moment, expected):
    monkeypatch.setenv("VUMLO_TZ", tz)
    assert mod.app.week_key(moment) == expected


async def test_a_digest_on_sunday_night_utc_is_mondays_in_kyiv(staff, plugin, monkeypatch):
    monkeypatch.setenv("VUMLO_TZ", "Europe/Kyiv")
    clock.freeze("2026-03-01T23:30:00Z")
    await staff.fake.run_job(plugin, "weekly-digest")
    assert digests(staff.fake)[0]["dedupe_key"].endswith(":2026-W10")


# ---- huge input ----------------------------------------------------------------------------------------------


async def test_six_hundred_students_at_risk_fit_the_report(world, plugin):
    fake = world.fake
    for i in range(600):
        fake.enroll(world.course, fake.add_user(f"Ім'я{i}", f"Прізвище{i}"))
    world.work(5)
    started = time.perf_counter()
    await world.fake.deliver(plugin, "grade.published", event_data(world))
    assert time.perf_counter() - started < 30
    data = report(world)["data"]
    rows = data["display"]["table"]["rows"]
    assert len(rows) <= 200 and len(json.dumps(data, ensure_ascii=False).encode()) <= 16 * 1024
    assert any(f["label"] == "More rows" and int(f["value"]) >= 400 for f in data["display"]["facts"])
    assert len(report(world)["summary"].encode()) <= 500
    assert report(world)["summary"] == "600 at high risk out of 600 students."
    await world.fake.run_job(plugin, "weekly-digest")
    mail = digests(fake)[0]
    assert "and 575 more, see the course page" in mail["text"] and len(mail["text"]) < 20000
